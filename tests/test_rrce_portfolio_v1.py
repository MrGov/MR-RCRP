from mrta_rect_coverage.experiments.rrce.portfolio import (
    build_conditions,
    generation_protocol_issues,
)


def test_portfolio_conditions_are_predeclared_and_distinct():
    conditions = build_conditions()
    assert [name for name, _ in conditions] == [
        "manual_fixed",
        "novel_fixed",
        "native_pair_portfolio",
        "full_cross_pair_portfolio",
    ]

    manual = conditions[0][1]
    novel = conditions[1][1]
    native = conditions[2][1]
    full = conditions[3][1]

    assert len(manual) == 1
    assert len(novel) == 1
    assert len(native) == 3
    assert len(full) == 9
    assert len(set(full)) == 9
    assert set(native).issubset(set(full))
    assert manual[0] in native
    assert novel[0] in native


def test_generation_protocol_accepts_complete_atomic_generation():
    row = {
        "termination_reason": "time",
        "solution_valid": True,
        "exact_check": True,
        "incomplete_iterations": 0,
        "generations_attempted": 2,
        "generations_completed": 2,
        "population_history": [
            {"attempted_children": 10, "target_children": 10},
            {"attempted_children": 10, "target_children": 10},
        ],
        "runtime_seconds": 20.4,
        "budget_seconds": 20.0,
        "fallback_events": [],
    }
    assert generation_protocol_issues(row) == []


def test_generation_protocol_rejects_partial_generation_and_fallback():
    row = {
        "termination_reason": "time",
        "solution_valid": True,
        "exact_check": True,
        "incomplete_iterations": 1,
        "generations_attempted": 2,
        "generations_completed": 1,
        "population_history": [
            {"attempted_children": 10, "target_children": 10},
            {"attempted_children": 4, "target_children": 10},
        ],
        "runtime_seconds": 20.4,
        "budget_seconds": 20.0,
        "fallback_events": [{"operator": "llm_destroy_novel"}],
    }
    issues = generation_protocol_issues(row)
    assert any("incomplete" in issue for issue in issues)
    assert any("generation" in issue for issue in issues)
    assert any("fallback" in issue for issue in issues)


def test_pair_portfolio_compatibility_reexport_is_preserved():
    from mrta_rect_coverage.heuristics.pair_portfolio import PairPortfolioSolver
    from mrta_rect_coverage.heuristics.structural_search import PairPortfolioSolver as LegacyImport

    assert PairPortfolioSolver is LegacyImport


def test_direct_solver_is_still_a_population_pair_solver():
    from mrta_rect_coverage.heuristics.direct_operator_solver import DirectDROperatorSolver
    from mrta_rect_coverage.heuristics.population_alns import PopulationPairSolver

    assert issubclass(DirectDROperatorSolver, PopulationPairSolver)
