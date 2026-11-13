"""Simple integration smoke test; run with pytest after copying to project/tests."""
from pathlib import Path

from mrta_rect_coverage.core.instance_loader import load_instance
from mrta_rect_coverage.heuristics.alns_solver import ALNSConfig
from mrta_rect_coverage.heuristics.population_alns import PopulationPairSolver


ROOT = Path(__file__).resolve().parents[1]


def test_population_search_validity():
    instance = load_instance(ROOT / 'data/R2_T10_0.txt')
    config = ALNSConfig.enhanced(
        iterations=None, max_runtime_seconds=0.5,
        random_seed=23, destroy_fraction=0.2,
        segment_length=10, priced_local_search=True,
    )
    solver = PopulationPairSolver(
        instance, constructor='spatial_sort', config=config,
        population_size=10, acceptance_mode='all',
    )
    solver.set_pairs([
        ('random_destroy', 'greedy_insertion'),
        ('bottleneck_route_destroy', 'regret_k_insertion'),
    ])
    result = solver.solve()
    assert solver._is_valid_full_solution(result.best_solution)
    assert result.iterations_completed == len(result.iteration_history)
    assert result.generations_attempted == len(result.population_history)
    assert result.generations_completed <= result.generations_attempted
    assert 1 <= result.effective_population_size <= 10
    assert config.iterations is None
    # Exact-DP verification, independent of the result's cached best evaluation.
    checked = solver.solution_evaluator.evaluate(result.best_solution)
    assert abs(checked.makespan - result.best_evaluation.makespan) < 1e-7
