"""Adaptive Large Neighborhood Search for MRTA rectangular coverage."""
from __future__ import annotations

from collections import Counter
import json
import math
import random
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Callable, Dict, List, Sequence, Tuple

from ..core.cost_matrix import CostMatrix
from ..core.dp_evaluator import RouteDPEvaluator
from ..core.incremental_route import RouteIncrementalEvaluator
from ..core.models import Instance, MultiRobotSolution, SolutionEvaluation
from ..core.solution_evaluator import MultiRobotSolutionEvaluator
from ..core.state_generator import generate_all_states
from ..llm.advisor_interface import Advisor, SearchContext
from ..llm.operator_evolution.protocols import DestroyContext, RepairContext
from ..llm.operator_evolution.candidate_execution import (
    CandidateExecutionResult,
    CandidateProxy,
    TRUSTED_EXECUTOR_IDENTITY,
    TRUSTED_EXECUTOR_SANDBOX_LEVEL,
)
from ..llm.operator_evolution.eligibility_policy import (
    validate_frozen_deployment_authorization,
    validate_registry_metadata,
)
from ..llm.operator_evolution.candidate_security import (
    code_sha256,
    validate_candidate_source,
)
from ..llm.operator_evolution.utils import is_solution_complete
from .baseline_solver import resolve_constructor
from .local_search import run_stronger_local_search
from .priced_local_search import run_priced_local_search
from .decision_audit import DecisionAuditRecorder, audit_destroy, audit_repair
from .search_budget import SearchBudgetExhausted

def _manhattan(first: Tuple[float, float], second: Tuple[float, float]) -> float:
    """Manhattan distance between two points."""

    return abs(first[0] - second[0]) + abs(first[1] - second[1])


def _dp_greedy_constructor(instance, route_dp, insertion_pricer) -> MultiRobotSolution:
    """Assign longest exact-DP singleton tasks by exact projected makespan."""
    routes = [[] for _ in range(instance.robot_count)]
    costs = [0.0] * instance.robot_count
    tasks = sorted(
        instance.tasks,
        key=lambda task: (-route_dp.evaluate_route([task.task_id]).total_cost, task.task_id),
    )
    for task in tasks:
        choices = []
        for robot, route in enumerate(routes):
            other_max = max((cost for idx, cost in enumerate(costs) if idx != robot), default=0.0)
            for position, route_cost in enumerate(insertion_pricer.insertion_costs(route, task.task_id)):
                choices.append((max(other_max, route_cost), len(route), robot, position, route_cost))
        _, _, robot, position, cost = min(choices)
        routes[robot].insert(position, task.task_id)
        costs[robot] = cost
    return MultiRobotSolution(routes=routes)


DestroyFn = Callable[[MultiRobotSolution, SolutionEvaluation, int], tuple[MultiRobotSolution, List[int]]]
RepairFn = Callable[[MultiRobotSolution, List[int], SolutionEvaluation], MultiRobotSolution]


@dataclass
class ALNSConfig:
    iterations: int | None = 200
    max_runtime_seconds: float | None = None  # Nominal search budget; checked between complete search units.
    destroy_fraction: float = 0.25
    acceptance: str = "improvement_only"  # or "simulated_annealing"
    initial_temperature: float | None = 5.0  # None calibrates from initial makespan.
    cooling_rate: float = 0.985
    cooling_schedule: str = "iteration"  # Legacy, or "progress" (time when bounded).
    initial_worsening_fraction: float = 0.01
    initial_acceptance_probability: float = 0.5
    final_temperature_ratio: float = 0.01
    weight_update: str = "cumulative"  # Legacy, or "segment".
    segment_length: int = 20
    reaction_factor: float = 0.2
    pair_selection_mode: str = "independent"  # Legacy V1, or "coupled" adaptive pair action.
    coupled_destroy_operator: str | None = None
    coupled_repair_operator: str | None = None
    random_seed: int = 0
    use_dp_aware_insertion: bool = False
    frozen_operator_registry_path: str | None = None
    use_frozen_repair: bool = False
    use_frozen_destroy: bool = False
    allow_generated_frozen_deployment: bool = False
    explicit_runtime_deployment_ack: bool = False
    allow_real_provider_frozen_deployment: bool = False
    explicit_runtime_risk_ack: bool = False
    runtime_authorization_source: str = ""
    # P1: make adaptive weights aware of per-iteration wall-clock cost. Only
    # meaningful under a fixed wall-clock budget; requires a calibrated reference.
    iteration_cost_penalty: bool = False
    iteration_cost_reference_seconds: float | None = None
    # M2: make operator selection spend-aware. Probability is multiplied by
    # (median measured call seconds / this operator's measured call seconds) ** exponent,
    # clipped so exploration cannot collapse. With homogeneous operator costs the
    # factor is 1.0 for every operator and selection is bit-identical to the baseline.
    cost_aware_selection: bool = False
    # "probability" discounts expensive operators in the roulette draw;
    # "throughput" keeps the draw uniform but credits the segment weight with
    # reward per unit time (an operator that earns the same reward in half the
    # time counts as two median-cost calls).
    cost_aware_mode: str = "probability"
    cost_aware_exponent: float = 1.0
    cost_aware_clip: float = 4.0
    transfer_gain_destroy: bool = False
    capture_operator_states: bool = False
    operator_minimum_uses: int = 0
    """Opt-in ruin criterion that scores candidate removals by exact DP transfer gain.

    For every task on the loaded routes it prices, with the same exact Route-DP the
    evaluator uses, (a) the cost released by taking the task out of its current route
    and (b) the cost added by inserting it, at an estimated best position, into another
    route.  The gain is (a) - (b); the ruin removes the highest-gain tasks, so the
    destruction itself is aimed at load rebalancing rather than at random or purely
    geometric selection.  Off by default: the manual baseline (B1) must not change.
    """

    cost_aware_min_samples: int = 1

    priced_local_search: bool = True
    """Local search that prices candidate moves from exact route tables.

    ``run_stronger_local_search`` evaluates every candidate move with a full Route-DP
    pass per robot.  On 8 robots x 80 tasks one unsuccessful scan of the five
    neighbourhoods costs about 9400 evaluations (~2 s), and most scans fail, so the
    local search ends up absorbing 30-80% of the iteration budget on large instances.

    The priced variant walks the same neighbours in the same order and accepts under
    the same ``candidate + 1e-9 < current`` rule, but prices each move from the exact
    forward/backward tables (removal ``O(64)``, insertion slot ``O(64)``, in-place
    replacement ``O(192)``) and prunes moves that provably cannot beat the current
    makespan.  Decisions are identical for the same state; only the arithmetic is
    shared, so this is a budget change rather than a different heuristic.

    Default on since E24 (``outputs/e24_priced_local_search_ablation``): at a fixed
    per-task wall clock the priced arm ran 2.52x the iterations and improved the paired
    makespan by a median +0.15% (95% CI [+0.16%, +1.80%], 9/4/3), local search dropping
    from a median 33.4 ms to 4.6 ms per iteration.  Set False to reproduce historical
    B1 traces bit for bit.
    """

    local_search_max_iterations: int | None = None
    """LS pass limit; None preserves solver-specific historical defaults."""

    decision_audit: bool = False
    """Record an exact decision-level audit of every destroy and repair call.

    The 8/3/1 credit assignment only sees the outcome of an iteration, which is
    filtered through simulated annealing acceptance, the destroy/repair coupling and
    the seed.  This switch records instead *what the operator decided*, priced by the
    same exact Route-DP tables the evaluator uses: which tasks were removed compared
    with the truly most expensive ones, and which robot each removed task was handed
    to compared with the route that would have minimised the summed cost or the
    makespan.  See ``heuristics/decision_audit.py``.

    The audit never changes a decision (only reads the pricer) and costs well under a
    millisecond per call, so it is safe to leave on during development runs.  It is
    off by default only to keep historical traces bit-for-bit comparable.
    """

    decision_driven_selection: bool = False
    """Feed the exact decision audit back into operator weights (H-Q).

    With this on, the reward credited to the selected destroy and repair is the
    quality of the decision itself rather than the 8/3/1 outcome score:

    * destroy quality = ``precision`` of the removal set, i.e. the fraction of
      removed tasks that belong to the truly most expensive ``k`` tasks under exact
      Route-DP marginal saving (1.0 = it removed exactly the right tasks, 1/N = it
      behaved like a uniform random removal);
    * repair quality = ``makespan_hit_rate``, i.e. the fraction of removed tasks that
      the operator handed to a route that minimises the exact resulting makespan
      (1.0 = every task went to a makespan-optimal route).

    Both are deterministic functions of the state, so the weights no longer average
    over acceptance, coupling and seed noise.  Rewards are scaled by 8.0 to keep the
    adaptive-weight range comparable with the outcome-based rule.  Fallback
    exclusion still applies afterwards.

    The *magnitude* of the repair regret is deliberately not used for credit: on this
    problem it is 0.7-1.2% of the makespan for every operator, so it saturates near
    1.0 and carries no discrimination.  It is still logged by the audit, where the
    spread across operators is visible.
    """

    @classmethod
    def enhanced(cls, **overrides) -> "ALNSConfig":
        """B1 preset; use iterations=None and max_runtime_seconds=n_tasks for E3."""
        options = dict(acceptance="simulated_annealing", initial_temperature=None,
                       cooling_schedule="progress", weight_update="segment")
        options.update(overrides)
        return cls(**options)

    def __post_init__(self) -> None:
        if self.iterations is None and self.max_runtime_seconds is None:
            raise ValueError("at least one termination limit is required")
        if self.iterations is not None and self.iterations < 0:
            raise ValueError("iterations must be nonnegative")
        if self.max_runtime_seconds is not None and (not math.isfinite(self.max_runtime_seconds) or self.max_runtime_seconds <= 0):
            raise ValueError("max_runtime_seconds must be finite and positive")
        if self.acceptance not in {"improvement_only", "simulated_annealing"}:
            raise ValueError("unknown acceptance strategy")
        if self.weight_update not in {"cumulative", "segment"} or self.cooling_schedule not in {"iteration", "progress"}:
            raise ValueError("unknown weight update or cooling schedule")
        if self.segment_length < 1 or not 0 < self.reaction_factor <= 1:
            raise ValueError("segment_length >= 1 and 0 < reaction_factor <= 1 required")
        if self.operator_minimum_uses < 0:
            raise ValueError("operator_minimum_uses must be nonnegative")
        if (self.local_search_max_iterations is not None
                and (isinstance(self.local_search_max_iterations, bool)
                     or not isinstance(self.local_search_max_iterations, int)
                     or self.local_search_max_iterations < 1)):
            raise ValueError("local_search_max_iterations must be a positive integer or None")
        if not 0 < self.initial_acceptance_probability < 1 or not 0 < self.initial_worsening_fraction < 1:
            raise ValueError("initial probability and worsening fraction must be in (0, 1)")
        if not 0 < self.final_temperature_ratio <= 1 or not 0 < self.cooling_rate <= 1:
            raise ValueError("cooling factors must be in (0, 1]")
        if self.initial_temperature is not None and (not math.isfinite(self.initial_temperature) or self.initial_temperature <= 0):
            raise ValueError("initial_temperature must be finite and positive")
        if self.iteration_cost_penalty:
            if self.max_runtime_seconds is None:
                raise ValueError(
                    "iteration_cost_penalty requires max_runtime_seconds "
                    "(a fixed iteration count makes the penalty meaningless)"
                )
            reference = self.iteration_cost_reference_seconds
            if reference is None or not math.isfinite(reference) or reference <= 0:
                raise ValueError(
                    "iteration_cost_penalty requires a positive calibrated "
                    "iteration_cost_reference_seconds"
                )
        if self.cost_aware_selection:
            if self.cost_aware_mode not in {"probability", "throughput"}:
                raise ValueError("cost_aware_mode must be probability or throughput")
            if not math.isfinite(self.cost_aware_exponent) or self.cost_aware_exponent < 0:
                raise ValueError("cost_aware_exponent must be finite and nonnegative")
            if not math.isfinite(self.cost_aware_clip) or self.cost_aware_clip < 1:
                raise ValueError("cost_aware_clip must be finite and >= 1")
            if self.cost_aware_min_samples < 1:
                raise ValueError("cost_aware_min_samples must be >= 1")


@dataclass
class OperatorRecord:
    uses: int = 0
    score: float = 0.0


@dataclass
class ALNSResult:
    best_solution: MultiRobotSolution
    best_evaluation: SolutionEvaluation
    iteration_history: List[dict]
    operator_usage_stats: Dict[str, Dict[str, OperatorRecord]]
    fallback_events: List[dict] = field(default_factory=list)
    runtime_seconds: float = 0.0  # Search wall time after initialization.
    iterations_completed: int = 0
    route_dp_calls: int = 0
    route_dp_cache_misses: int = 0
    termination_reason: str = "iterations"
    initial_temperature: float = 0.0
    initial_makespan: float = 0.0
    pair_action_stats: Dict[str, float | int] = field(default_factory=dict)
    timing_breakdown_seconds: Dict[str, float] = field(default_factory=dict)
    generated_operator_execution: Dict[str, Dict[str, dict]] = field(default_factory=dict)
    iteration_cost_reference_seconds: float | None = None
    # [cumulative seconds, calls] per operator, used by spend-aware selection (M2).
    operator_time_stats: Dict[str, Dict[str, List[float]]] = field(default_factory=dict)
    # Decision-level audit per operator (exact placement quality), recorded only
    # when ``config.decision_audit`` is on; it never feeds back into the search.
    decision_audit: dict | None = None
    incomplete_iterations: int = 0
    incomplete_iteration_records: List[dict] = field(default_factory=list)
    initialization_seconds: float = field(default=0.0, kw_only=True)


class ALNSSolver:
    """A research-oriented ALNS framework with problem-specific operators."""

    def __init__(
        self,
        instance: Instance,
        *,
        constructor: str = "spatial_sort",
        config: ALNSConfig | None = None,
        advisor: Advisor | None = None,
    ):
        self.instance = instance
        self.config = config or ALNSConfig()
        if self.config.use_dp_aware_insertion:
            raise ValueError(
                "dp_aware_insertion is a compatibility alias for greedy_insertion, "
                "not an independent repair operator"
            )
        if self.config.pair_selection_mode not in {"independent", "coupled"}:
            raise ValueError("pair_selection_mode must be independent or coupled")
        if self.config.pair_selection_mode == "coupled" and not (
            self.config.coupled_destroy_operator and self.config.coupled_repair_operator
        ):
            raise ValueError("coupled selection requires a configured destroy/repair pair")
        self.advisor = advisor
        self.rng = random.Random(self.config.random_seed)

        self.states_by_task = generate_all_states(instance)
        self.cost_matrix = CostMatrix(
            instance.depot,
            self.states_by_task,
            travel_speed=instance.travel_speed,
        )
        self.route_dp = RouteDPEvaluator(self.cost_matrix, self.states_by_task)
        # Exact insertion pricing without re-running the route DP per candidate:
        # same optimum, O(one table build per route) instead of O(len(route)) per slot.
        self.insertion_pricer = RouteIncrementalEvaluator(
            self.cost_matrix, self.states_by_task
        )
        self.solution_evaluator = MultiRobotSolutionEvaluator(
            self.route_dp, instance=instance
        )
        self._full_evaluation_scope: str | None = None
        self._full_evaluation_time = {"initial": 0.0, "local_search": 0.0}
        original_full_evaluate = self.solution_evaluator.evaluate

        def timed_full_evaluate(solution):
            started = perf_counter()
            try:
                return original_full_evaluate(solution)
            finally:
                if self._full_evaluation_scope is not None:
                    self._full_evaluation_time[self._full_evaluation_scope] += perf_counter() - started

        self.solution_evaluator.evaluate = timed_full_evaluate

        if isinstance(constructor, str) and constructor.strip().lower() == "dp_greedy":
            self.initial_solution = _dp_greedy_constructor(instance, self.route_dp, self.insertion_pricer)
        else:
            self.initial_solution = resolve_constructor(constructor)(instance)
        self._task_centres: Dict[int, Tuple[float, float]] = {
            task.task_id: (
                (task.x_left + task.x_right) / 2.0,
                (task.y_bottom + task.y_top) / 2.0,
            )
            for task in instance.tasks
        }

        self.destroy_ops: Dict[str, DestroyFn] = {
            "random_destroy": self._random_destroy,
            "bottleneck_route_destroy": self._bottleneck_route_destroy,
            "geometry_aware_destroy": self._geometry_aware_destroy,
        }
        if self.config.transfer_gain_destroy:
            self.destroy_ops["transfer_gain_destroy"] = self._transfer_gain_destroy
        self.repair_ops: Dict[str, RepairFn] = {
            "greedy_insertion": self._greedy_insertion,
            "regret_k_insertion": self._regret_k_insertion,
            "bottleneck_balancing_insertion": self._bottleneck_balancing_insertion,
        }
        self.fallback_events: List[dict] = []
        self.generated_route_dp_calls = 0
        self.generated_route_dp_cache_misses = 0
        self.frozen_repair_ops: set[str] = set()
        self.frozen_destroy_ops: set[str] = set()

        self._register_frozen_operators()

        self.destroy_weights = {name: 1.0 for name in self.destroy_ops}
        self.repair_weights = {}
        for name in self.repair_ops:
            self.repair_weights[name] = 1.0

        self.operator_stats: Dict[str, Dict[str, OperatorRecord]] = {
            "destroy": {name: OperatorRecord() for name in self.destroy_ops},
            "repair": {name: OperatorRecord() for name in self.repair_ops},
        }
        self.segment_stats = {
            group: {name: OperatorRecord() for name in records}
            for group, records in self.operator_stats.items()
        }
        # [cumulative seconds, calls] per operator, for spend-aware selection (M2).
        self.operator_time_stats: Dict[str, Dict[str, List[float]]] = {
            "destroy": {name: [0.0, 0.0] for name in self.destroy_ops},
            "repair": {name: [0.0, 0.0] for name in self.repair_ops},
        }
        # Same, scoped to the current adaptive-weight segment.
        self.segment_time_stats: Dict[str, Dict[str, List[float]]] = {
            group: {name: [0.0, 0.0] for name in records}
            for group, records in self.operator_time_stats.items()
        }
        self._last_selection_action = "independent"
        self.coupled_selection_preference = 1.0
        self.pair_action_stats = {
            "uses": 0,
            "successful_uses": 0,
            "accepted": 0,
            "global_best": 0,
            "reward": 0.0,
            "fallbacks": 0,
            "independent_coincidental_uses": 0,
        }
        self.pair_selection_segment = {
            "independent": OperatorRecord(),
            "coupled": OperatorRecord(),
        }
        self.generated_operator_execution = {"destroy": {}, "repair": {}}
        # Populated by solve() when config.decision_audit is on; observation only.
        self._decision_recorder: DecisionAuditRecorder | None = None

    def register_development_repair(self, proxy: CandidateProxy, *, name: str) -> None:
        """Add a loader-validated, bounded repair for development experiments."""
        if not isinstance(proxy, CandidateProxy) or not proxy.expected_code_hash:
            raise ValueError("development repair requires a hash-bound CandidateProxy")
        if name in self.repair_ops:
            raise ValueError(f"duplicate repair name: {name}")
        self.repair_ops[name] = self._wrap_external_repair(proxy, name)
        self.frozen_repair_ops.add(name)
        self.repair_weights[name] = 1.0
        self.operator_stats["repair"][name] = OperatorRecord()
        self.segment_stats["repair"][name] = OperatorRecord()
        self.operator_time_stats["repair"][name] = [0.0, 0.0]
        self.segment_time_stats["repair"][name] = [0.0, 0.0]

    def register_bounded_repair(self, kernel, *, name: str) -> None:
        """Register the trusted two-step kernel; its policy stays in a worker."""
        from .bounded_repair_search import BoundedRepairSearch
        if not isinstance(kernel, BoundedRepairSearch) or kernel.solver is not self:
            raise ValueError("Expected this solver's bounded repair kernel")
        if name in self.repair_ops:
            raise ValueError(f"duplicate repair name: {name}")
        self.repair_ops[name] = kernel
        self.repair_weights[name] = 1.0
        self.operator_stats["repair"][name] = OperatorRecord()
        self.segment_stats["repair"][name] = OperatorRecord()
        self.operator_time_stats["repair"][name] = [0.0, 0.0]
        self.segment_time_stats["repair"][name] = [0.0, 0.0]

    def register_development_destroy(self, proxy: CandidateProxy, *, name: str) -> None:
        """Add a loader-validated, bounded destroy to the existing adaptive pool."""
        if not isinstance(proxy, CandidateProxy) or not proxy.expected_code_hash:
            raise ValueError("development destroy requires a hash-bound CandidateProxy")
        if name in self.destroy_ops:
            raise ValueError(f"duplicate destroy name: {name}")
        self.destroy_ops[name] = self._wrap_external_destroy(proxy, name)
        self.frozen_destroy_ops.add(name)
        self.destroy_weights[name] = 1.0
        self.operator_stats["destroy"][name] = OperatorRecord()
        self.segment_stats["destroy"][name] = OperatorRecord()
        self.operator_time_stats["destroy"][name] = [0.0, 0.0]
        self.segment_time_stats["destroy"][name] = [0.0, 0.0]

    def solve(self) -> ALNSResult:
        solve_started_at = perf_counter()
        if self.config.pair_selection_mode == "coupled" and (
            self.config.coupled_destroy_operator not in self.destroy_ops
            or self.config.coupled_repair_operator not in self.repair_ops
        ):
            raise ValueError("configured coupled pair must be registered before solve()")
        self.insertion_pricer.clear_cache()
        current_solution = MultiRobotSolution(routes=[list(route) for route in self.initial_solution.routes])
        self._full_evaluation_scope = "initial"
        current_eval = self.solution_evaluator.evaluate(current_solution)
        self._full_evaluation_scope = None
        initial_full_evaluation_seconds = self._full_evaluation_time["initial"]
        calls_start = self.route_dp.statistics()["calls"] + self.generated_route_dp_calls
        misses_start = self.route_dp.statistics()["cache_misses"] + self.generated_route_dp_cache_misses

        best_solution = MultiRobotSolution(routes=[list(route) for route in current_solution.routes])
        best_eval = current_eval
        history: List[dict] = []

        initial_makespan = current_eval.makespan
        initial_temperature = self._initial_temperature(initial_makespan)
        temperature = initial_temperature
        recent_best: List[float] = [best_eval.makespan]
        phase_seconds = {
            "destroy_execution_seconds": 0.0,
            "partial_evaluation_seconds": 0.0,
            "repair_execution_seconds": 0.0,
            "local_search_seconds": 0.0,
        }
        self._decision_recorder = (
            DecisionAuditRecorder()
            if self.config.decision_audit or self.config.decision_driven_selection
            else None
        )

        # Initial solution evaluation and setup are outside the search budget.
        started_at = perf_counter()
        initialization_seconds = started_at - solve_started_at

        iteration = 0
        termination_reason = "iterations"
        incomplete_iteration_records: List[dict] = []
        while self.config.iterations is None or iteration < self.config.iterations:
            elapsed = perf_counter() - started_at
            if self.config.max_runtime_seconds is not None and elapsed >= self.config.max_runtime_seconds:
                termination_reason = "time"
                break
            iteration += 1
            iteration_started = perf_counter()
            if self.config.cooling_schedule == "progress":
                temperature = self._progress_temperature(initial_temperature, elapsed, iteration - 1)
            context = self._build_context(best_eval, current_eval, recent_best)
            self._last_selection_action = "independent"
            selection_probability = (self._coupled_selection_probability()
                                     if self.config.pair_selection_mode == "coupled" else 0.0)
            destroy_name, repair_name, phase = self._select_operators(context)
            iteration_start_eval = current_eval
            iteration_start_solution = MultiRobotSolution(
                routes=[list(route) for route in current_solution.routes]
            )

            destroy_fn = self.destroy_ops[destroy_name]
            repair_fn = self.repair_ops[repair_name]
            fallback_event_start = len(self.fallback_events)

            remove_count = max(1, int(self.config.destroy_fraction * self.instance.task_count))
            try:
                stage_started = perf_counter()
                partial_solution, removed_tasks = destroy_fn(current_solution, current_eval, remove_count)
                destroy_seconds = perf_counter() - stage_started
                phase_seconds["destroy_execution_seconds"] += destroy_seconds

                stage_started = perf_counter()
                partial_eval = self.solution_evaluator.evaluate_partial(partial_solution)
                partial_evaluation_seconds = perf_counter() - stage_started
                phase_seconds["partial_evaluation_seconds"] += partial_evaluation_seconds

                stage_started = perf_counter()
                repaired_solution = repair_fn(partial_solution, removed_tasks, partial_eval)
                repair_seconds = perf_counter() - stage_started
                phase_seconds["repair_execution_seconds"] += repair_seconds
            except SearchBudgetExhausted as exc:
                termination_reason = "structural_budget"
                incomplete_iteration_records.append({
                    "iteration": iteration, "destroy": destroy_name, "repair": repair_name,
                    "selected_pair": getattr(self, "_selected_pair", None),
                    "phase": exc.phase, "detail": exc.detail,
                    "current_makespan": current_eval.makespan,
                    "best_makespan": best_eval.makespan,
                    "solution_retained": True, "reward": 0.0,
                })
                break

            decision_destroy_audit = None
            decision_repair_audit = None
            if (self._decision_recorder is not None
                    or self.config.decision_driven_selection):
                # Observation only: reads the pricer, returns nothing the search uses.
                decision_destroy_audit, decision_repair_audit = (
                    self._audit_iteration_decision(
                        destroy_name,
                        repair_name,
                        solution_routes=current_solution.routes,
                        removed_tasks=removed_tasks,
                        partial_routes=partial_solution.routes,
                        partial_costs=partial_eval.per_robot_costs,
                        repaired_routes=repaired_solution.routes,
                    )
                )

            stage_started = perf_counter()
            self._full_evaluation_scope = "local_search"
            try:
                refined_solution, refined_eval = self._run_local_search(repaired_solution)
            except SearchBudgetExhausted as exc:
                termination_reason = "structural_budget"
                incomplete_iteration_records.append({
                    "iteration": iteration, "destroy": destroy_name, "repair": repair_name,
                    "selected_pair": getattr(self, "_selected_pair", None),
                    "phase": exc.phase, "detail": exc.detail,
                    "current_makespan": current_eval.makespan,
                    "best_makespan": best_eval.makespan,
                    "solution_retained": True, "reward": 0.0,
                })
                break
            finally:
                self._full_evaluation_scope = None
            local_search_seconds = perf_counter() - stage_started
            phase_seconds["local_search_seconds"] += local_search_seconds
            measured_stage_seconds = (
                destroy_seconds + partial_evaluation_seconds
                + repair_seconds + local_search_seconds
            )
            self._record_operator_time("destroy", destroy_name, destroy_seconds)
            self._record_operator_time("repair", repair_name, repair_seconds)

            previous_eval = current_eval
            accepted, reason = self._accept(current_eval, refined_eval, temperature)
            if accepted:
                current_solution = refined_solution
                current_eval = refined_eval

            # Raw score keeps the original 8/3/1 semantics and alone decides
            # whether a new global best was found; only the reward that feeds
            # operator weights is cost-weighted.
            score_raw = 0.0
            if refined_eval.makespan + 1e-9 < best_eval.makespan:
                best_solution = MultiRobotSolution(routes=[list(route) for route in refined_solution.routes])
                best_eval = refined_eval
                score_raw = 8.0
            elif accepted and refined_eval.makespan + 1e-9 < previous_eval.makespan:
                score_raw = 3.0
            elif accepted:
                score_raw = 1.0

            score = score_raw
            cost_penalty_factor = 1.0
            if self.config.iteration_cost_penalty:
                reference = float(self.config.iteration_cost_reference_seconds)  # type: ignore[arg-type]
                cost_penalty_factor = min(
                    1.0, math.sqrt(reference / max(measured_stage_seconds, 1e-12))
                )
                score = score_raw * cost_penalty_factor

            iteration_fallbacks = self.fallback_events[fallback_event_start:]
            fallback_types = {
                event["operator_type"] for event in iteration_fallbacks
            }
            fallback_used = bool(iteration_fallbacks)
            fallback_reason = "; ".join(
                str(event["fallback_reason"]) for event in iteration_fallbacks
            )
            generated_selected = (
                destroy_name in self.frozen_destroy_ops
                or repair_name in self.frozen_repair_ops
            )
            generated_destroy = destroy_name in self.frozen_destroy_ops
            generated_repair = repair_name in self.frozen_repair_ops
            selected_configured_pair = (
                destroy_name == self.config.coupled_destroy_operator
                and repair_name == self.config.coupled_repair_operator
            )
            coupled_pair_selected = self._last_selection_action == "coupled" and selected_configured_pair
            attribution_ambiguous = (
                fallback_used and generated_destroy and generated_repair
            )
            if attribution_ambiguous:
                destroy_reward = 0.0
                repair_reward = 0.0
                reward_attribution = {
                    "destroy": "ambiguous_excluded",
                    "repair": "ambiguous_excluded",
                }
            else:
                destroy_reward = (
                    0.0
                    if generated_destroy and "destroy" in fallback_types
                    else score
                )
                repair_reward = (
                    0.0
                    if generated_repair and "repair" in fallback_types
                    else score
                )
                reward_attribution = {
                    "destroy": "fallback_excluded"
                    if generated_destroy and "destroy" in fallback_types
                    else "credited",
                    "repair": "fallback_excluded"
                    if generated_repair and "repair" in fallback_types
                    else "credited",
                }

            decision_quality = None
            if (self.config.decision_driven_selection
                    and decision_destroy_audit is not None
                    and decision_repair_audit is not None):
                # H-Q: credit the decision, not the outcome.  Both qualities are
                # exact and deterministic, so the weights stop averaging over
                # acceptance, coupling and seed noise.  Scaling by 8.0 keeps the
                # adaptive-weight range comparable with the 8/3/1 rule.
                repair_profile = decision_repair_audit.summary()
                if repair_profile.get("calls"):
                    destroy_quality = min(1.0, max(0.0, decision_destroy_audit.precision))
                    repair_quality = min(
                        1.0, max(0.0, float(repair_profile["makespan_hit_rate"]))
                    )
                    decision_quality = {
                        "destroy": destroy_quality,
                        "repair": repair_quality,
                    }
                    if reward_attribution["destroy"] == "credited":
                        destroy_reward = 8.0 * destroy_quality
                    if reward_attribution["repair"] == "credited":
                        repair_reward = 8.0 * repair_quality

            coupled_pair_fallback = coupled_pair_selected and fallback_used
            if coupled_pair_selected:
                self.pair_action_stats["uses"] += 1
                self.pair_selection_segment["coupled"].uses += 1
                if coupled_pair_fallback:
                    self.pair_action_stats["fallbacks"] += 1
                else:
                    self.pair_action_stats["successful_uses"] += 1
                    self.pair_action_stats["accepted"] += int(accepted)
                    new_global_best = score_raw >= 8.0
                    self.pair_action_stats["global_best"] += int(new_global_best)
                    self.pair_action_stats["reward"] += score
                    self.pair_selection_segment["coupled"].score += score
            elif self.config.pair_selection_mode == "coupled":
                self.pair_selection_segment["independent"].uses += 1
                self.pair_selection_segment["independent"].score += score

            self._update_operator_stats("destroy", destroy_name, destroy_reward)
            self._update_operator_stats("repair", repair_name, repair_reward)
            if self.config.weight_update == "cumulative" or iteration % self.config.segment_length == 0:
                self._update_weights()
            if (self.config.pair_selection_mode == "coupled"
                    and iteration % self.config.segment_length == 0):
                self._update_coupled_selection_preference()

            iteration_elapsed = perf_counter() - iteration_started
            other_iteration_seconds = max(0.0, iteration_elapsed - measured_stage_seconds)

            history.append(
                {
                    "iteration": iteration,
                    "phase": phase,
                    "destroy": destroy_name,
                    "repair": repair_name,
                    **({
                        "state_routes": [list(route) for route in iteration_start_solution.routes],
                    } if self.config.capture_operator_states else {}),
                    "accepted": accepted,
                    "accept_reason": reason,
                    "current_makespan": current_eval.makespan,
                    "best_makespan": best_eval.makespan,
                    "temperature": temperature,
                    "elapsed_seconds": perf_counter() - started_at,
                    "route_dp_calls": self.route_dp.statistics()["calls"] + self.generated_route_dp_calls - calls_start,
                    "route_dp_cache_misses": self.route_dp.statistics()["cache_misses"] + self.generated_route_dp_cache_misses - misses_start,
                    "candidate_makespan": refined_eval.makespan,
                    "candidate_delta": refined_eval.makespan - previous_eval.makespan,
                    **({
                        "removed_tasks": list(removed_tasks),
                        "partial_routes": [list(route) for route in partial_solution.routes],
                        "repaired_routes": [list(route) for route in repaired_solution.routes],
                        "refined_routes": [list(route) for route in refined_solution.routes],
                        "per_robot_costs": list(iteration_start_eval.per_robot_costs),
                    } if self.config.capture_operator_states else {}),
                    "fallback_used": fallback_used,
                    "fallback_reason": fallback_reason,
                    "llm_operator_success": generated_selected and not fallback_used,
                    "attribution_ambiguous": attribution_ambiguous,
                    "reward_attribution": reward_attribution,
                    "selection_action": self._last_selection_action,
                    "actively_selected_frozen_pair": coupled_pair_selected,
                    "independent_selection_coincidental_frozen_pair": (
                        self._last_selection_action == "independent"
                        and selected_configured_pair
                    ),
                    "coupled_pair_fallback": coupled_pair_fallback,
                    "stage_timings_seconds": {
                        "destroy_execution": destroy_seconds,
                        "partial_evaluation": partial_evaluation_seconds,
                        "repair_execution": repair_seconds,
                        "local_search": local_search_seconds,
                        "other": other_iteration_seconds,
                    },
                    "coupled_selection_probability": selection_probability,
                    "coupled_selection_preference": self.coupled_selection_preference,
                    "measured_stage_seconds": measured_stage_seconds,
                    "cost_penalty_factor": cost_penalty_factor,
                    "score_raw": score_raw,
                    "score_effective": score,
                    "cost_factors": {
                        "destroy": self._cost_factor("destroy", destroy_name),
                        "repair": self._cost_factor("repair", repair_name),
                    },
                    "decision_quality": decision_quality,
                    "destroy_reward": destroy_reward,
                    "repair_reward": repair_reward,
                }
            )

            recent_best.append(best_eval.makespan)
            if len(recent_best) > 20:
                recent_best = recent_best[-20:]
            temperature = max(1e-4, temperature * self.config.cooling_rate)

        return ALNSResult(
            best_solution=best_solution,
            best_evaluation=best_eval,
            iteration_history=history,
            operator_usage_stats=self.operator_stats,
            fallback_events=list(self.fallback_events),
            runtime_seconds=perf_counter() - started_at,
            initialization_seconds=initialization_seconds,
            iterations_completed=iteration-len(incomplete_iteration_records),
            route_dp_calls=self.route_dp.statistics()["calls"] + self.generated_route_dp_calls - calls_start,
            route_dp_cache_misses=self.route_dp.statistics()["cache_misses"] + self.generated_route_dp_cache_misses - misses_start,
            termination_reason=termination_reason,
            initial_temperature=initial_temperature,
            initial_makespan=initial_makespan,
            pair_action_stats=dict(self.pair_action_stats),
            timing_breakdown_seconds={
                **phase_seconds,
                "initial_full_evaluation_seconds": initial_full_evaluation_seconds,
                "local_search_full_evaluation_seconds": self._full_evaluation_time["local_search"],
                "full_evaluation_seconds": sum(self._full_evaluation_time.values()),
                "other_seconds": max(
                    0.0,
                    perf_counter() - started_at - sum(phase_seconds.values()),
                ),
            },
            generated_operator_execution=self.generated_operator_execution,
            iteration_cost_reference_seconds=self.config.iteration_cost_reference_seconds,
            operator_time_stats={
                group: {name: list(record) for name, record in records.items()}
                for group, records in self.operator_time_stats.items()
            },
            decision_audit=(
                None if self._decision_recorder is None
                else self._decision_recorder.summary()
            ),
            incomplete_iterations=len(incomplete_iteration_records),
            incomplete_iteration_records=incomplete_iteration_records,
        )

    def _run_local_search(
        self,
        solution: MultiRobotSolution,
        *,
        max_iterations: int | None = None,
    ):
        """Shared host-side LS implementation used by ALNS and Population ALNS."""
        if max_iterations is None:
            max_iterations = self.config.local_search_max_iterations
        if max_iterations is None:
            max_iterations = 1  # Preserve ordinary ALNSSolver's historical default.
        if isinstance(max_iterations, bool) or not isinstance(max_iterations, int) or max_iterations < 1:
            raise ValueError("max_iterations must be a positive integer")
        if self.config.priced_local_search:
            return run_priced_local_search(
                solution,
                self.solution_evaluator,
                self.insertion_pricer,
                max_iterations=max_iterations,
            )
        return run_stronger_local_search(
            solution,
            self.solution_evaluator,
            max_iterations=max_iterations,
        )

    def _initial_temperature(self, makespan: float) -> float:
        if self.config.initial_temperature is not None:
            return self.config.initial_temperature
        # A 1% worsening has probability p at the start; no extra DP evaluations.
        return max(1e-9, -self.config.initial_worsening_fraction * makespan /
                   math.log(self.config.initial_acceptance_probability))

    def _progress_temperature(self, initial: float, elapsed: float, completed: int) -> float:
        progress = (elapsed / self.config.max_runtime_seconds
                    if self.config.max_runtime_seconds is not None
                    else completed / max(1, self.config.iterations or 1))
        return initial * self.config.final_temperature_ratio ** min(1.0, max(0.0, progress))

    def _register_frozen_operators(self) -> None:
        registry_path = self.config.frozen_operator_registry_path
        if not registry_path:
            return

        path = Path(registry_path)
        if not path.exists():
            return

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            self._record_fallback(
                "repair",
                "__registry__",
                "registry_validation",
                f"registry read failed: {type(exc).__name__}: {exc}",
            )
            return
        if not isinstance(payload, dict):
            self._record_fallback(
                "repair",
                "__registry__",
                "registry_validation",
                "registry top level must be an object",
            )
            return

        if self.config.use_frozen_repair:
            repair_rows = payload.get("repair", [])
            if not isinstance(repair_rows, list):
                self._record_fallback(
                    "repair", "__registry__", "registry_validation",
                    "registry repair field must be a list",
                )
                repair_rows = []
            for row in repair_rows:
                if not self._is_well_formed_registry_row(row):
                    self._record_fallback(
                        "repair", "__registry__", "registry_validation",
                        "malformed repair registry row",
                    )
                    continue
                name = row["name"]
                fn = self._load_external_function(
                    Path(row["file_path"]),
                    "repair",
                    name,
                    row,
                )
                if fn is not None:
                    self.repair_ops[name] = self._wrap_external_repair(fn, name)
                    self.frozen_repair_ops.add(name)

        if self.config.use_frozen_destroy:
            destroy_rows = payload.get("destroy", [])
            if not isinstance(destroy_rows, list):
                self._record_fallback(
                    "destroy", "__registry__", "registry_validation",
                    "registry destroy field must be a list",
                )
                destroy_rows = []
            for row in destroy_rows:
                if not self._is_well_formed_registry_row(row):
                    self._record_fallback(
                        "destroy", "__registry__", "registry_validation",
                        "malformed destroy registry row",
                    )
                    continue
                name = row["name"]
                fn = self._load_external_function(
                    Path(row["file_path"]),
                    "destroy",
                    name,
                    row,
                )
                if fn is not None:
                    self.destroy_ops[name] = self._wrap_external_destroy(fn, name)
                    self.frozen_destroy_ops.add(name)

    @staticmethod
    def _is_well_formed_registry_row(row) -> bool:
        return (
            isinstance(row, dict)
            and isinstance(row.get("name"), str)
            and bool(row.get("name"))
            and isinstance(row.get("file_path"), str)
            and bool(row.get("file_path"))
        )

    def _load_external_function(
        self,
        file_path: Path,
        operator_type: str,
        operator_name: str,
        metadata: dict,
    ):
        if not file_path.exists():
            self._record_fallback(
                operator_type, operator_name, "import", "file_not_found"
            )
            return None

        metadata_valid, metadata_reason, timeout_ms = validate_registry_metadata(
            metadata
        )
        if not metadata_valid:
            self._record_fallback(
                operator_type,
                operator_name,
                "registry_validation",
                metadata_reason,
            )
            return None

        deployment_allowed, failure_type, authorization_reason = (
            validate_frozen_deployment_authorization(
                metadata,
                allow_real_provider_frozen_deployment=(
                    self.config.allow_real_provider_frozen_deployment
                ),
                explicit_runtime_risk_ack=self.config.explicit_runtime_risk_ack,
                allow_generated_frozen_deployment=(
                    self.config.allow_generated_frozen_deployment
                ),
                explicit_runtime_deployment_ack=(
                    self.config.explicit_runtime_deployment_ack
                ),
                runtime_authorization_source=(
                    self.config.runtime_authorization_source
                ),
                effective_sandbox_level=TRUSTED_EXECUTOR_SANDBOX_LEVEL,
                executor_identity=TRUSTED_EXECUTOR_IDENTITY,
            )
        )
        if not deployment_allowed:
            self._record_fallback(
                operator_type,
                operator_name,
                "runtime_authorization",
                authorization_reason,
                execution_status=failure_type,
                failure_type=failure_type,
            )
            return None

        try:
            source_text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            self._record_fallback(
                operator_type,
                operator_name,
                "source_read",
                f"{type(exc).__name__}: {exc}",
                execution_status="source_read_failed",
            )
            return None

        if code_sha256(source_text) != metadata["code_hash"]:
            self._record_fallback(
                operator_type, operator_name, "import", "hash_mismatch"
            )
            return None

        try:
            validate_candidate_source(source_text, operator_type)
        except Exception as exc:  # noqa: BLE001 - generated source validation.
            self._record_fallback(
                operator_type,
                operator_name,
                "security_validation",
                str(exc),
                execution_status="validation_failed",
            )
            return None

        return CandidateProxy(
            path=file_path,
            operator_type=operator_type,
            expected_code_hash=metadata["code_hash"],
            timeout_ms=timeout_ms,
        )

    def _record_fallback(
        self,
        operator_type: str,
        operator_name: str,
        stage: str,
        reason: str,
        *,
        execution_status: str | None = None,
        failure_type: str | None = None,
        outcome: CandidateExecutionResult | None = None,
    ) -> None:
        event = {
            "operator_type": operator_type,
            "operator_name": operator_name,
            "stage": stage,
            "reason": reason,
            "fallback_used": True,
            "fallback_reason": reason,
        }
        if execution_status is not None:
            event["execution_status"] = execution_status
        if failure_type is not None:
            event["failure_type"] = failure_type
        if outcome is not None:
            event.update(
                {
                    "runtime_ms": outcome.runtime_ms,
                    "wall_time_ms": outcome.wall_time_ms,
                    "exit_code": outcome.exit_code,
                    "stdout": outcome.stdout,
                    "stderr": outcome.stderr,
                    "stdout_truncated": outcome.stdout_truncated,
                    "stderr_truncated": outcome.stderr_truncated,
                    "sandbox_level": outcome.sandbox_level,
                    "effective_sandbox_level": outcome.effective_sandbox_level,
                    "executor_identity": outcome.executor_identity,
                }
            )
        self.fallback_events.append(event)

    def _execute_external(self, external_fn, args: tuple) -> CandidateExecutionResult:
        if isinstance(external_fn, CandidateProxy):
            outcome = external_fn.execute(args, timeout_ms=external_fn.timeout_ms)
            stats = self.generated_operator_execution[external_fn.operator_type]
            row = stats.setdefault(external_fn.path.stem, {
                "calls": 0,
                "successes": 0,
                "failures": 0,
                "wall_time_seconds": 0.0,
                "run_request_seconds": 0.0,
                "route_dp_calls": 0,
                "route_dp_cache_misses": 0,
            })
            row["calls"] += 1
            row["successes"] += int(outcome.status == "success")
            row["failures"] += int(outcome.status != "success")
            row["wall_time_seconds"] += outcome.wall_time_ms / 1000.0
            row["run_request_seconds"] += outcome.runtime_ms / 1000.0
            row["route_dp_calls"] += outcome.route_dp_calls
            row["route_dp_cache_misses"] += outcome.route_dp_cache_misses
            return outcome
        try:
            result = external_fn(*args)
            return CandidateExecutionResult(status="success", runtime_ms=0.0, result=result)
        except Exception as exc:  # noqa: BLE001 - trusted compatibility path.
            return CandidateExecutionResult(
                status="runtime_error",
                runtime_ms=0.0,
                error_message=f"{type(exc).__name__}: {exc}",
            )

    def _record_execution_fallback(
        self,
        operator_type: str,
        operator_name: str,
        outcome: CandidateExecutionResult,
    ) -> None:
        self._record_fallback(
            operator_type,
            operator_name,
            "runtime",
            outcome.error_message or f"candidate {outcome.status}",
            execution_status=outcome.status,
            outcome=outcome,
        )

    def _wrap_external_repair(self, external_fn, operator_name: str):
        def _wrapped(
            partial_solution: MultiRobotSolution,
            removed_tasks: List[int],
            partial_eval: SolutionEvaluation,
        ) -> MultiRobotSolution:
            bottleneck = 0
            if partial_eval.per_robot_costs:
                bottleneck = int(max(range(len(partial_eval.per_robot_costs)), key=partial_eval.per_robot_costs.__getitem__))
            context = RepairContext(
                instance=self.instance,
                per_robot_costs=list(partial_eval.per_robot_costs),
                route_costs_makespan=partial_eval.makespan,
                bottleneck_route_id=bottleneck,
            )
            outcome = self._execute_external(
                external_fn,
                (
                    MultiRobotSolution(routes=[list(route) for route in partial_solution.routes]),
                    list(removed_tasks),
                    context,
                    self.rng,
                ),
            )
            if outcome.status != "success":
                self._record_execution_fallback("repair", operator_name, outcome)
                return self._greedy_insertion(partial_solution, removed_tasks, partial_eval)

            self.generated_route_dp_calls += outcome.route_dp_calls
            self.generated_route_dp_cache_misses += outcome.route_dp_cache_misses

            try:
                repaired = outcome.result.solution
            except Exception as exc:  # noqa: BLE001 - generated return contract.
                contract_error = CandidateExecutionResult(
                    status="runtime_error",
                    runtime_ms=outcome.runtime_ms,
                    error_message=f"invalid repair result: {exc}",
                    wall_time_ms=outcome.wall_time_ms,
                    exit_code=outcome.exit_code,
                )
                self._record_execution_fallback("repair", operator_name, contract_error)
                return self._greedy_insertion(partial_solution, removed_tasks, partial_eval)

            if not self._is_valid_full_solution(repaired):
                self._record_fallback(
                    "repair",
                    operator_name,
                    "contract_validation",
                    "repair returned an invalid or incomplete solution",
                    execution_status="invalid_solution",
                    outcome=outcome,
                )
                return self._greedy_insertion(partial_solution, removed_tasks, partial_eval)
            return repaired

        return _wrapped

    def _wrap_external_destroy(self, external_fn, operator_name: str):
        def _wrapped(
            solution: MultiRobotSolution,
            evaluation: SolutionEvaluation,
            remove_count: int,
        ) -> tuple[MultiRobotSolution, List[int]]:
            context = DestroyContext(
                instance=self.instance,
                per_robot_costs=list(evaluation.per_robot_costs),
                route_costs_makespan=evaluation.makespan,
                remove_count=remove_count,
            )
            outcome = self._execute_external(
                external_fn,
                (
                    MultiRobotSolution(routes=[list(route) for route in solution.routes]),
                    context,
                    self.rng,
                ),
            )
            if outcome.status != "success":
                self._record_execution_fallback("destroy", operator_name, outcome)
                return self._random_destroy(solution, evaluation, remove_count)

            try:
                partial_solution = outcome.result.partial_solution
                removed_tasks = list(outcome.result.removed_tasks)
            except Exception as exc:  # noqa: BLE001 - generated return contract.
                contract_error = CandidateExecutionResult(
                    status="runtime_error",
                    runtime_ms=outcome.runtime_ms,
                    error_message=f"invalid destroy result: {exc}",
                    wall_time_ms=outcome.wall_time_ms,
                    exit_code=outcome.exit_code,
                )
                self._record_execution_fallback("destroy", operator_name, contract_error)
                return self._random_destroy(solution, evaluation, remove_count)

            if len(removed_tasks) != min(remove_count, self.instance.task_count) or not self._is_valid_destroy_partition(
                solution, partial_solution, removed_tasks
            ):
                self._record_fallback(
                    "destroy",
                    operator_name,
                    "contract_validation",
                    "destroy returned an inconsistent task partition",
                    execution_status="invalid_solution",
                    outcome=outcome,
                )
                return self._random_destroy(solution, evaluation, remove_count)
            return partial_solution, removed_tasks

        return _wrapped

    def _is_valid_full_solution(self, solution: MultiRobotSolution) -> bool:
        if not self._has_valid_route_shape(solution, self.instance.robot_count):
            return False
        try:
            return is_solution_complete(solution, self.instance)
        except (TypeError, ValueError, AttributeError):
            return False

    @staticmethod
    def _has_valid_route_shape(solution, expected_route_count: int) -> bool:
        return (
            isinstance(solution, MultiRobotSolution)
            and isinstance(solution.routes, list)
            and len(solution.routes) == expected_route_count
            and all(
                isinstance(route, list)
                and all(type(task_id) is int for task_id in route)
                for route in solution.routes
            )
        )

    def _is_valid_destroy_partition(
        self,
        original: MultiRobotSolution,
        partial: MultiRobotSolution,
        removed_tasks: List[int],
    ) -> bool:
        if not self._has_valid_route_shape(original, len(original.routes)):
            return False
        if not self._has_valid_route_shape(partial, len(original.routes)):
            return False
        if not isinstance(removed_tasks, list) or not all(
            type(task_id) is int for task_id in removed_tasks
        ):
            return False
        original_tasks = [task for route in original.routes for task in route]
        remaining_tasks = [task for route in partial.routes for task in route]
        return (
            Counter(remaining_tasks) + Counter(removed_tasks)
            == Counter(original_tasks)
            and not (set(remaining_tasks) & set(removed_tasks))
            and len(removed_tasks) == len(set(removed_tasks))
        )

    def _build_context(
        self,
        best_eval: SolutionEvaluation,
        current_eval: SolutionEvaluation,
        recent_best: List[float],
    ) -> SearchContext:
        bottleneck_route_id = 0
        if current_eval.per_robot_costs:
            bottleneck_route_id = int(
                max(range(len(current_eval.per_robot_costs)), key=current_eval.per_robot_costs.__getitem__)
            )

        operator_summary = {
            group: {
                name: {"uses": stat.uses, "score": stat.score}
                for name, stat in stats.items()
            }
            for group, stats in self.operator_stats.items()
        }

        return SearchContext(
            best_makespan=best_eval.makespan,
            per_route_costs=list(current_eval.per_robot_costs),
            bottleneck_route_id=bottleneck_route_id,
            recent_improvement_history=list(recent_best),
            operator_performance=operator_summary,
        )

    def _select_operators(self, context: SearchContext) -> tuple[str, str, str]:
        phase = "default"
        if self.advisor is not None:
            suggestion = self.advisor.suggest_destroy_repair(context)
            intensify = suggestion.get("intensify", False)
            phase = "intensify" if intensify else "diversify"
            destroy_name = suggestion.get("destroy_operator")
            repair_name = suggestion.get("repair_operator")
            if destroy_name in self.destroy_ops and repair_name in self.repair_weights:
                self._last_selection_action = "advisor"
                return str(destroy_name), str(repair_name), phase

        if self.config.pair_selection_mode == "coupled":
            if self.rng.random() < self._coupled_selection_probability():
                self._last_selection_action = "coupled"
                return (
                    str(self.config.coupled_destroy_operator),
                    str(self.config.coupled_repair_operator),
                    phase,
                )
        if self.config.operator_minimum_uses:
            untried_destroy = [
                name for name, stats in self.operator_stats["destroy"].items()
                if stats.uses < self.config.operator_minimum_uses
            ]
            untried_repair = [
                name for name, stats in self.operator_stats["repair"].items()
                if stats.uses < self.config.operator_minimum_uses
            ]
            if untried_destroy or untried_repair:
                self._last_selection_action = "minimum_exploration"
                return (
                    self.rng.choice(untried_destroy) if untried_destroy else self._weighted_pick(self.destroy_weights, "destroy"),
                    self.rng.choice(untried_repair) if untried_repair else self._weighted_pick(self.repair_weights, "repair"),
                    phase,
                )
        self._last_selection_action = "independent"
        destroy_name = self._weighted_pick(self.destroy_weights, "destroy")
        repair_name = self._weighted_pick(self.repair_weights, "repair")
        if (destroy_name == self.config.coupled_destroy_operator
                and repair_name == self.config.coupled_repair_operator):
            self.pair_action_stats["independent_coincidental_uses"] += 1
        return destroy_name, repair_name, phase

    def _coupled_selection_probability(self) -> float:
        """Use the configured pair's independent roulette chance as its prior."""
        destroy_name = self.config.coupled_destroy_operator
        repair_name = self.config.coupled_repair_operator
        if destroy_name not in self.destroy_weights or repair_name not in self.repair_weights:
            return 0.0
        destroy_total = sum(max(1e-6, value) for value in self.destroy_weights.values())
        repair_total = sum(max(1e-6, value) for value in self.repair_weights.values())
        baseline = (
            max(1e-6, self.destroy_weights[destroy_name]) / destroy_total
            * max(1e-6, self.repair_weights[repair_name]) / repair_total
        )
        odds = (baseline / max(1e-12, 1.0 - baseline)) * self.coupled_selection_preference
        return min(0.5, max(1e-6, odds / (1.0 + odds)))

    def _update_coupled_selection_preference(self) -> None:
        """React to relative mean action reward while keeping the roulette prior."""
        pair = self.pair_selection_segment["coupled"]
        independent = self.pair_selection_segment["independent"]
        if pair.uses and independent.uses:
            pair_mean = max(0.1, pair.score / pair.uses)
            independent_mean = max(0.1, independent.score / independent.uses)
            self.coupled_selection_preference *= (
                pair_mean / independent_mean
            ) ** self.config.reaction_factor
            self.coupled_selection_preference = min(
                20.0, max(0.05, self.coupled_selection_preference)
            )
        pair.uses = pair.score = 0.0
        independent.uses = independent.score = 0.0

    def _weighted_pick(self, weights: Dict[str, float], group: str | None = None) -> str:
        names = list(weights.keys())
        if group is None:
            values = [max(1e-6, weights[name]) for name in names]
        else:
            values = [
                max(1e-6, weights[name]) * self._cost_factor(group, name)
                for name in names
            ]
        chosen = self.rng.choices(names, weights=values, k=1)[0]
        return chosen

    def _audit_iteration_decision(
        self,
        destroy_name: str,
        repair_name: str,
        *,
        solution_routes,
        removed_tasks,
        partial_routes,
        partial_costs,
        repaired_routes,
    ):
        """Score what this iteration's destroy and repair actually decided.

        Every number comes from the exact Route-DP tables, so it is deterministic
        given the state and independent of acceptance, seed and makespan noise.
        Returns ``(destroy_audit, repair_audit)``; either may be ``None`` when the
        decision cannot be attributed.  Recording is a side effect, never a
        requirement: instrumentation must not abort a search iteration.
        """

        try:
            destroy_audit = audit_destroy(
                solution_routes, removed_tasks, self.insertion_pricer
            )
            repair_audit = audit_repair(
                partial_routes,
                partial_costs,
                removed_tasks,
                repaired_routes,
                self.insertion_pricer,
            )
        except (ValueError, KeyError):
            # A generated operator may return a state the audit cannot attribute
            # (for example a task outside every route).
            return None, None

        recorder = self._decision_recorder
        if recorder is not None:
            recorder.record_destroy(destroy_name, destroy_audit)
            recorder.record_repair(repair_name, repair_audit)
        return destroy_audit, repair_audit

    def _record_operator_time(self, group: str, name: str, seconds: float) -> None:
        spent = max(0.0, seconds)
        record = self.operator_time_stats.get(group, {}).get(name)
        if record is not None:
            record[0] += spent
            record[1] += 1.0
        segment = self.segment_time_stats.get(group, {}).get(name)
        if segment is not None:
            segment[0] += spent
            segment[1] += 1.0

    def _mean_operator_seconds(self, group: str, name: str) -> float | None:
        record = self.operator_time_stats.get(group, {}).get(name)
        if record is None or record[1] < self.config.cost_aware_min_samples:
            return None
        if record[0] <= 0:
            return None
        return record[0] / record[1]

    def _cost_reference_seconds(self, group: str) -> float | None:
        """Median measured call seconds over operators with enough samples."""
        means = [
            value
            for name in self.operator_time_stats.get(group, {})
            if (value := self._mean_operator_seconds(group, name)) is not None
        ]
        if len(means) < 2:
            return None
        return statistics.median(means)

    def _cost_factor(self, group: str, name: str) -> float:
        """Down-weight operators that cost more seconds per call than the median.

        Returns 1.0 unless spend-aware selection is on and at least two operators
        have measurements, so an unmeasured or homogeneous pool is untouched.
        """
        if not self.config.cost_aware_selection:
            return 1.0
        if self.config.cost_aware_mode != "probability":
            # Throughput mode keeps the draw uniform and credits the weights instead.
            return 1.0
        reference = self._cost_reference_seconds(group)
        mean = self._mean_operator_seconds(group, name)
        if reference is None or mean is None:
            return 1.0
        factor = (reference / mean) ** self.config.cost_aware_exponent
        clip = self.config.cost_aware_clip
        return min(clip, max(1.0 / clip, factor))

    def _accept(
        self,
        current_eval: SolutionEvaluation,
        candidate_eval: SolutionEvaluation,
        temperature: float,
    ) -> tuple[bool, str]:
        delta = candidate_eval.makespan - current_eval.makespan
        if delta <= 1e-9:
            return True, "improvement"

        if self.config.acceptance == "simulated_annealing":
            prob = math.exp(-delta / max(1e-6, temperature))
            if self.rng.random() < prob:
                return True, "sa"
        return False, "reject"

    def _update_operator_stats(self, group: str, name: str, reward: float) -> None:
        rec = self.operator_stats[group][name]
        rec.uses += 1
        rec.score += reward
        segment = self.segment_stats[group][name]
        segment.uses += 1
        segment.score += reward

    def _update_weights(self) -> None:
        if self.config.weight_update == "segment":
            # React to the last segment, retaining (1-rho) of the prior weight.
            # Unused operators retain their weight; a small floor keeps exploration.
            rho = self.config.reaction_factor
            throughput = (
                self.config.cost_aware_selection
                and self.config.cost_aware_mode == "throughput"
            )
            for group, weights in (("destroy", self.destroy_weights), ("repair", self.repair_weights)):
                reference = None
                if throughput:
                    measured = [
                        self.segment_time_stats.get(group, {}).get(name, [0.0, 0.0])[0]
                        for name, rec in self.segment_stats[group].items()
                        if rec.uses
                        and self.segment_time_stats.get(group, {}).get(name, [0.0, 0.0])[0] > 0
                    ]
                    if len(measured) >= 2:
                        reference = statistics.median(measured)
                for name, rec in self.segment_stats[group].items():
                    if rec.uses:
                        effective_uses = float(rec.uses)
                        if reference is not None:
                            seconds = self.segment_time_stats.get(group, {}).get(name, [0.0, 0.0])[0]
                            if seconds > 0:
                                # One "median-cost call" of search time; an operator that
                                # earns the same reward in half the time counts twice.
                                effective_uses = max(1e-9, seconds / reference)
                        weights[name] = max(
                            0.1,
                            (1 - rho) * weights[name] + rho * rec.score / effective_uses,
                        )
                    rec.uses = 0
                    rec.score = 0.0
                    if name in self.segment_time_stats.get(group, {}):
                        self.segment_time_stats[group][name] = [0.0, 0.0]
            return
        for name, rec in self.operator_stats["destroy"].items():
            self.destroy_weights[name] = 1.0 + rec.score / max(1, rec.uses)
        for name in self.repair_weights:
            rec = self.operator_stats["repair"][name]
            self.repair_weights[name] = 1.0 + rec.score / max(1, rec.uses)

    def _task_map(self) -> Dict[int, object]:
        return {task.task_id: task for task in self.instance.tasks}

    def _remove_tasks(
        self,
        solution: MultiRobotSolution,
        tasks_to_remove: Sequence[int],
    ) -> tuple[MultiRobotSolution, List[int]]:
        remove_set = set(tasks_to_remove)
        new_routes: List[List[int]] = []
        removed: List[int] = []
        for route in solution.routes:
            kept = []
            for task_id in route:
                if task_id in remove_set:
                    removed.append(task_id)
                else:
                    kept.append(task_id)
            new_routes.append(kept)
        return MultiRobotSolution(routes=new_routes), removed

    def _estimate_insert_position(self, route: List[int], task_id: int) -> int:
        """Cheapest insertion slot by Manhattan detour on task centres (no DP)."""

        centre = self._task_centres[task_id]
        depot = self.instance.depot
        best_position = 0
        best_detour = float("inf")
        for position in range(len(route) + 1):
            before = depot if position == 0 else self._task_centres[route[position - 1]]
            after = depot if position == len(route) else self._task_centres[route[position]]
            detour = _manhattan(before, centre) + _manhattan(centre, after) - _manhattan(before, after)
            if detour < best_detour - 1e-12:
                best_detour = detour
                best_position = position
        return best_position

    def _transfer_gain_destroy(
        self,
        solution: MultiRobotSolution,
        evaluation: SolutionEvaluation,
        remove_count: int,
    ) -> tuple[MultiRobotSolution, List[int]]:
        """Ruin the routes whose tasks can be moved elsewhere at the lowest DP cost."""

        costs = list(evaluation.per_robot_costs)
        if not costs or len(solution.routes) < 2:
            return self._random_destroy(solution, evaluation, remove_count)

        target = min(remove_count, sum(len(route) for route in solution.routes))
        if target <= 0:
            return self._random_destroy(solution, evaluation, remove_count)

        scored: List[tuple[float, int]] = []
        scored_ids: set[int] = set()
        for route_index in sorted(range(len(solution.routes)), key=lambda idx: -costs[idx]):
            route = list(solution.routes[route_index])
            if not route:
                continue
            current = costs[route_index]
            for task_id in route:
                released = current - self.route_dp.evaluate_route([t for t in route if t != task_id]).total_cost
                added = float("inf")
                for other_index, other_route in enumerate(solution.routes):
                    if other_index == route_index:
                        continue
                    position = self._estimate_insert_position(other_route, task_id)
                    trial = list(other_route)
                    trial.insert(position, task_id)
                    delta = self.route_dp.evaluate_route(trial).total_cost - costs[other_index]
                    if delta < added:
                        added = delta
                if added == float("inf"):
                    continue
                scored.append((released - added, task_id))
                scored_ids.add(task_id)
            if len(scored) >= target:
                break

        if not scored:
            return self._random_destroy(solution, evaluation, remove_count)

        scored.sort(key=lambda item: (-item[0], item[1]))
        chosen = [task_id for _, task_id in scored[:target]]
        return self._remove_tasks(solution, chosen)

    def _random_destroy(
        self,
        solution: MultiRobotSolution,
        evaluation: SolutionEvaluation,
        remove_count: int,
    ) -> tuple[MultiRobotSolution, List[int]]:
        all_tasks = [task_id for route in solution.routes for task_id in route]
        sample = self.rng.sample(all_tasks, min(remove_count, len(all_tasks))) if all_tasks else []
        return self._remove_tasks(solution, sample)

    def _bottleneck_route_destroy(
        self,
        solution: MultiRobotSolution,
        evaluation: SolutionEvaluation,
        remove_count: int,
    ) -> tuple[MultiRobotSolution, List[int]]:
        if not evaluation.per_robot_costs:
            return self._random_destroy(solution, evaluation, remove_count)
        bottleneck = int(max(range(len(evaluation.per_robot_costs)), key=evaluation.per_robot_costs.__getitem__))
        route = solution.routes[bottleneck]
        if not route:
            return self._random_destroy(solution, evaluation, remove_count)
        ordered = list(route)
        self.rng.shuffle(ordered)
        return self._remove_tasks(solution, ordered[:remove_count])

    def _geometry_aware_destroy(
        self,
        solution: MultiRobotSolution,
        evaluation: SolutionEvaluation,
        remove_count: int,
    ) -> tuple[MultiRobotSolution, List[int]]:
        """Problem-specific destroy using rectangle aspect and sweep asymmetry."""

        task_lookup = self._task_map()
        mode_spread: Dict[int, float] = {}
        for task_id, states in self.states_by_task.items():
            proc = [state.processing_time for state in states]
            mode_spread[task_id] = max(proc) - min(proc)

        scored: List[tuple[float, int]] = []
        for route_idx, route in enumerate(solution.routes):
            route_weight = 1.0
            if evaluation.per_robot_costs and route_idx == int(
                max(range(len(evaluation.per_robot_costs)), key=evaluation.per_robot_costs.__getitem__)
            ):
                route_weight = 1.5
            for task_id in route:
                task = task_lookup[task_id]
                aspect = max(task.width / task.height, task.height / task.width)
                score = route_weight * (aspect + 0.1 * mode_spread.get(task_id, 0.0))
                scored.append((score, task_id))

        scored.sort(reverse=True)
        chosen = [task_id for _, task_id in scored[:remove_count]]
        if not chosen:
            return self._random_destroy(solution, evaluation, remove_count)
        return self._remove_tasks(solution, chosen)

    def _best_insertion_for_task(
        self,
        solution: MultiRobotSolution,
        base_costs: List[float],
        task_id: int,
        *,
        objective: str,
    ) -> tuple[int, int, float]:
        best_robot = 0
        best_index = 0
        best_score = float("inf")

        for robot_idx, route in enumerate(solution.routes):
            others_max = max((cost for idx, cost in enumerate(base_costs) if idx != robot_idx), default=0.0)
            priced = self.insertion_pricer.insertion_costs(route, task_id)
            for insert_idx, route_cost in enumerate(priced):
                new_makespan = max(others_max, route_cost)

                if objective == "balance":
                    projected = list(base_costs)
                    projected[robot_idx] = route_cost
                    avg = sum(projected) / len(projected) if projected else 0.0
                    balance_penalty = sum(abs(v - avg) for v in projected) / max(1, len(projected))
                    score = new_makespan + 0.1 * balance_penalty
                else:
                    score = new_makespan

                if score < best_score - 1e-9:
                    best_robot = robot_idx
                    best_index = insert_idx
                    best_score = score

        return best_robot, best_index, best_score

    def _greedy_insertion(
        self,
        partial_solution: MultiRobotSolution,
        removed_tasks: List[int],
        partial_eval: SolutionEvaluation,
    ) -> MultiRobotSolution:
        routes = [list(route) for route in partial_solution.routes]
        base_costs = list(partial_eval.per_robot_costs)
        for task_id in removed_tasks:
            robot, insert_idx, _ = self._best_insertion_for_task(
                MultiRobotSolution(routes=routes),
                base_costs,
                task_id,
                objective="makespan",
            )
            routes[robot].insert(insert_idx, task_id)
            base_costs[robot] = self.route_dp.evaluate_route(routes[robot]).total_cost
        return MultiRobotSolution(routes=routes)

    def _regret_k_insertion(
        self,
        partial_solution: MultiRobotSolution,
        removed_tasks: List[int],
        partial_eval: SolutionEvaluation,
    ) -> MultiRobotSolution:
        routes = [list(route) for route in partial_solution.routes]
        base_costs = list(partial_eval.per_robot_costs)
        remaining = list(removed_tasks)

        while remaining:
            best_task = remaining[0]
            best_choice = (0, 0, float("inf"))
            best_regret = -float("inf")

            for task_id in remaining:
                choices: List[tuple[int, int, float]] = []
                for robot_idx, route in enumerate(routes):
                    others_max = max((cost for idx, cost in enumerate(base_costs) if idx != robot_idx), default=0.0)
                    for insert_idx, route_cost in enumerate(
                        self.insertion_pricer.insertion_costs(route, task_id)
                    ):
                        score = max(others_max, route_cost)
                        choices.append((robot_idx, insert_idx, score))
                choices.sort(key=lambda x: x[2])
                best = choices[0]
                second = choices[1] if len(choices) > 1 else choices[0]
                regret = second[2] - best[2]
                if regret > best_regret:
                    best_regret = regret
                    best_task = task_id
                    best_choice = best

            robot, insert_idx, _ = best_choice
            routes[robot].insert(insert_idx, best_task)
            base_costs[robot] = self.route_dp.evaluate_route(routes[robot]).total_cost
            remaining.remove(best_task)

        return MultiRobotSolution(routes=routes)

    def _bottleneck_balancing_insertion(
        self,
        partial_solution: MultiRobotSolution,
        removed_tasks: List[int],
        partial_eval: SolutionEvaluation,
    ) -> MultiRobotSolution:
        routes = [list(route) for route in partial_solution.routes]
        base_costs = list(partial_eval.per_robot_costs)
        for task_id in removed_tasks:
            robot, insert_idx, _ = self._best_insertion_for_task(
                MultiRobotSolution(routes=routes),
                base_costs,
                task_id,
                objective="balance",
            )
            routes[robot].insert(insert_idx, task_id)
            base_costs[robot] = self.route_dp.evaluate_route(routes[robot]).total_cost
        return MultiRobotSolution(routes=routes)

    def _dp_aware_insertion(
        self,
        partial_solution: MultiRobotSolution,
        removed_tasks: List[int],
        partial_eval: SolutionEvaluation,
    ) -> MultiRobotSolution:
        """Compatibility alias; greedy insertion already uses exact Route DP."""

        return self._greedy_insertion(partial_solution, removed_tasks, partial_eval)


def solve_with_alns(
    instance: Instance,
    *,
    constructor: str = "spatial_sort",
    config: ALNSConfig | None = None,
    advisor: Advisor | None = None,
) -> ALNSResult:
    solver = ALNSSolver(instance, constructor=constructor, config=config, advisor=advisor)
    return solver.solve()
