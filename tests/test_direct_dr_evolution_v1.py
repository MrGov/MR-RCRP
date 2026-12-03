from mrta_rect_coverage.llm.operator_evolution.candidate_security import validate_candidate_source
from mrta_rect_coverage.llm.prompts.direct_dr import (
    MANUAL_DESTROY_SEED,
    MANUAL_REPAIR_SEED,
    build_direct_destroy_prompt,
    build_direct_repair_prompt,
)


def test_manual_direct_seeds_match_candidate_contract():
    validate_candidate_source(MANUAL_DESTROY_SEED, "destroy")
    validate_candidate_source(MANUAL_REPAIR_SEED, "repair")


def test_repair_prompt_exposes_exact_incremental_pricer():
    prompt = build_direct_repair_prompt(
        round_id=0,
        seed_source=MANUAL_REPAIR_SEED,
        destroy_source=MANUAL_DESTROY_SEED,
        mode="seeded",
        n=1,
    )
    assert "context.insertion_pricer.insertion_costs" in prompt
    assert "context.insertion_pricer.route_cost" in prompt
    assert "Return complete Python source" in prompt


def test_destroy_prompt_requests_complete_operator_not_score_policy():
    prompt = build_direct_destroy_prompt(
        round_id=0,
        seed_source=MANUAL_DESTROY_SEED,
        mode="seeded",
        n=1,
    )
    assert "def destroy(solution, context, rng)" in prompt
    assert "Do not return scores" in prompt
