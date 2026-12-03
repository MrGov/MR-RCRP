"""Regression tests for generation-atomic budgets and shared LS execution."""
from pathlib import Path
from types import SimpleNamespace
import random

import pytest

from mrta_rect_coverage.core.instance_loader import load_instance
from mrta_rect_coverage.heuristics import alns_solver as alns_module
from mrta_rect_coverage.heuristics import population_alns as population_module
from mrta_rect_coverage.heuristics.alns_solver import ALNSConfig, ALNSSolver
from mrta_rect_coverage.heuristics.population_alns import PopulationPairSolver
from mrta_rect_coverage.heuristics.search_budget import SearchBudgetExhausted
from mrta_rect_coverage.heuristics.structural_search import (
    StructuralExecutor,
    StructuralKernel,
)


ROOT = Path(__file__).resolve().parents[1]


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def make_population_solver():
    instance = load_instance(ROOT / "data/R2_T10_0.txt")
    config = ALNSConfig.enhanced(
        iterations=None,
        max_runtime_seconds=1.0,
        random_seed=23,
        destroy_fraction=0.2,
        segment_length=10,
        priced_local_search=True,
        local_search_max_iterations=None,
    )
    solver = PopulationPairSolver(
        instance,
        constructor="spatial_sort",
        config=config,
        population_size=2,
        acceptance_mode="all",
    )
    solver.set_pairs([("random_destroy", "greedy_insertion")])
    return solver


def test_population_finishes_all_children_after_deadline_expires_mid_generation(
    monkeypatch,
):
    solver = make_population_solver()
    clock = FakeClock()
    monkeypatch.setattr(alns_module, "perf_counter", clock)
    monkeypatch.setattr(population_module, "perf_counter", clock)

    calls = []

    def complete_child(solution, *, max_iterations):
        calls.append(max_iterations)
        # Deadline expires during the first child's LS.
        clock.now = 2.0
        return solution, solver.solution_evaluator.evaluate(solution)

    monkeypatch.setattr(solver, "_run_local_search", complete_child)
    result = solver.solve()

    # Population size is two: both children in the already-started generation
    # must finish even though the deadline expired during child one.
    assert len(calls) == 2
    assert calls == [solver.instance.task_count] * 2
    assert result.termination_reason == "time"
    assert result.generations_attempted == 1
    assert result.generations_completed == 1
    assert result.population_history[0]["attempted_children"] == 2
    assert result.population_history[0]["target_children"] == 2
    assert result.incomplete_iterations == 0


def test_alns_finishes_current_iteration_after_deadline_expires(monkeypatch):
    instance = load_instance(ROOT / "data/R2_T10_0.txt")
    config = ALNSConfig.enhanced(
        iterations=None,
        max_runtime_seconds=1.0,
        random_seed=23,
        priced_local_search=True,
    )
    solver = ALNSSolver(instance, constructor="spatial_sort", config=config)
    clock = FakeClock()
    monkeypatch.setattr(alns_module, "perf_counter", clock)

    def complete_iteration(solution, *, max_iterations=None):
        clock.now = 2.0
        return solution, solver.solution_evaluator.evaluate(solution)

    monkeypatch.setattr(solver, "_run_local_search", complete_iteration)
    result = solver.solve()

    assert result.termination_reason == "time"
    assert result.iterations_completed == 1
    assert len(result.iteration_history) == 1
    assert result.incomplete_iterations == 0
    assert result.runtime_seconds >= 1.0


@pytest.mark.parametrize("solver_type", [ALNSSolver, PopulationPairSolver])
def test_shared_ls_helper_honours_explicit_configuration(monkeypatch, solver_type):
    instance = load_instance(ROOT / "data/R2_T10_0.txt")
    config = ALNSConfig(iterations=1, local_search_max_iterations=7)
    if solver_type is PopulationPairSolver:
        solver = solver_type(
            instance,
            constructor="spatial_sort",
            config=config,
            population_size=2,
        )
    else:
        solver = solver_type(instance, constructor="spatial_sort", config=config)

    observed = []

    def fake_priced_search(solution, evaluator, pricer, *, max_iterations):
        observed.append(max_iterations)
        return solution, evaluator.evaluate(solution)

    monkeypatch.setattr(alns_module, "run_priced_local_search", fake_priced_search)
    solver._run_local_search(solver.initial_solution)
    assert observed == [7]


def test_plain_alns_keeps_historical_one_pass_default(monkeypatch):
    instance = load_instance(ROOT / "data/R2_T10_0.txt")
    solver = ALNSSolver(
        instance,
        constructor="spatial_sort",
        config=ALNSConfig(iterations=1),
    )
    observed = []

    def fake_priced_search(solution, evaluator, pricer, *, max_iterations):
        observed.append(max_iterations)
        return solution, evaluator.evaluate(solution)

    monkeypatch.setattr(alns_module, "run_priced_local_search", fake_priced_search)
    solver._run_local_search(solver.initial_solution)
    assert observed == [1]


def test_structural_kernel_does_not_interrupt_on_global_deadline():
    kernel = StructuralKernel(
        SimpleNamespace(_structural_deadline=0.0),
        lambda features, rng: None,
    )
    assert kernel._check("repair") is None


def test_structural_price_cap_remains_an_independent_safety_limit():
    kernel = StructuralKernel(
        SimpleNamespace(_structural_deadline=0.0),
        lambda features, rng: None,
        price_cap=1,
    )
    kernel._new_record()
    with pytest.raises(SearchBudgetExhausted):
        kernel._priced("test", lambda: None, units=2)
    assert kernel.records[-1]["status"] == "budget_exhausted"


def test_structural_executor_uses_fixed_worker_timeout():
    class FakeBackend:
        timeout_ms = 150

        def __init__(self):
            self.timeouts = []
            self.closed = False

        def execute(self, payload, *, timeout_ms):
            self.timeouts.append(timeout_ms)
            return SimpleNamespace(
                status="timeout",
                error_message="synthetic timeout",
                result=None,
                wall_time_ms=150.0,
                runtime_ms=150.0,
                startup_ms=0.0,
                validation_import_ms=0.0,
                execution_stages={},
            )

        def close(self):
            self.closed = True

    executor = StructuralExecutor.__new__(StructuralExecutor)
    executor.backend = FakeBackend()
    executor.samples = []

    with pytest.raises(RuntimeError, match="synthetic timeout"):
        executor({}, random.Random(23))

    assert executor.backend.timeouts == [150]
    assert executor.backend.closed


def test_invalid_local_search_limit_is_rejected():
    with pytest.raises(ValueError, match="local_search_max_iterations"):
        ALNSConfig(iterations=1, local_search_max_iterations=0)
    with pytest.raises(ValueError, match="local_search_max_iterations"):
        ALNSConfig(iterations=1, local_search_max_iterations=True)
