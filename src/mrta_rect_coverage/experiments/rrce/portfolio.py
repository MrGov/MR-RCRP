"""Four-condition Direct D/R Portfolio Full Solve validation.

This is the first multi-pair Population LNS validation stage. It deliberately
uses the existing equal-initialized PairPortfolioSolver roulette policy; the
compatibility graph is not yet used to bias weights.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack
import hashlib
import json
import math
from pathlib import Path
from statistics import mean
from time import perf_counter

from ...core.instance_loader import load_instance
from ...heuristics.alns_solver import ALNSConfig
from ...heuristics.direct_operator_solver import DirectDROperatorSolver
from ...llm.operator_evolution.direct_registry import (
    GENERATED_NAMES,
    load_direct_candidate_proxies,
    register_direct_candidates,
)

ROOT = Path(__file__).resolve().parents[4]
DEFAULT_SOURCE = ROOT / "outputs/direct_dr_evolution_v1"
DEFAULT_CROSS = ROOT / "outputs/direct_dr_cross_001"
DEFAULT_OUTPUT = ROOT / "outputs/rrce_portfolio_v1_001"

MANUAL_DESTROY = "bottleneck_route_destroy"
MANUAL_REPAIR = "regret_k_insertion"
INSTANCE_RELATIVE = "data/structural_benchmark_v1/development/HV-GEOM/R2_T20_0.txt"


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False, default=str),
        encoding="utf-8",
    )
    temporary.replace(path)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_conditions():
    """Return the predeclared Manual / fixed / native-portfolio / full-portfolio arms."""
    manual = (MANUAL_DESTROY, MANUAL_REPAIR)
    seeded = (GENERATED_NAMES["destroy_seeded"], GENERATED_NAMES["repair_seeded"])
    novel = (GENERATED_NAMES["destroy_novel"], GENERATED_NAMES["repair_novel"])
    destroyers = (MANUAL_DESTROY, GENERATED_NAMES["destroy_seeded"], GENERATED_NAMES["destroy_novel"])
    repairs = (MANUAL_REPAIR, GENERATED_NAMES["repair_seeded"], GENERATED_NAMES["repair_novel"])
    full_cross = tuple((destroy, repair) for destroy in destroyers for repair in repairs)
    return (
        ("manual_fixed", (manual,)),
        ("novel_fixed", (novel,)),
        ("native_pair_portfolio", (manual, seeded, novel)),
        ("full_cross_pair_portfolio", full_cross),
    )


def generation_protocol_issues(row: dict) -> list[str]:
    """Pure protocol check; a best route is not enough if a generation was incomplete."""
    issues = []

    def check(condition, message):
        if not condition:
            issues.append(message)

    check(row.get("termination_reason") == "time", "termination was not normal time expiry")
    check(row.get("solution_valid") is True, "best solution failed the host feasibility check")
    check(row.get("exact_check") is True, "independent exact makespan check failed")
    check(row.get("incomplete_iterations") == 0, "one or more child iterations were incomplete")
    history = row.get("population_history") or []
    check(bool(history), "no generation completed")
    check(
        row.get("generations_attempted") == row.get("generations_completed") == len(history),
        "generation counters differ or a generation was incomplete",
    )
    check(
        all(g.get("attempted_children") == g.get("target_children") for g in history),
        "a generation did not evaluate every frozen parent",
    )
    check(
        row.get("runtime_seconds", 0.0) >= row.get("budget_seconds", math.inf),
        "search terminated before the nominal search budget",
    )
    check(not row.get("fallback_events"), "one or more generated-operator fallbacks occurred")
    return issues


def _validate_inputs(source: Path, cross_dir: Path, output: Path):
    source = source.resolve()
    cross_dir = cross_dir.resolve()
    output = output.resolve()

    for label, path in (("source", source), ("cross probe", cross_dir)):
        if not path.is_dir() or not path.is_relative_to(ROOT):
            raise FileNotFoundError(f"Missing or out-of-project {label} directory: {path}")
    if not output.is_relative_to(ROOT) or output == ROOT:
        raise ValueError("Output must be a new directory inside the project root")
    if output.exists():
        raise FileExistsError(f"Output already exists; choose a fresh directory: {output}")
    if any(output == p or output.is_relative_to(p) or p.is_relative_to(output)
           for p in (source, cross_dir)):
        raise ValueError("Output, source and Cross Probe directories must be independent")

    config = read_json(source / "experiment_config.json")
    expected = {
        "instance_path": INSTANCE_RELATIVE,
        "seed": 23,
        "search_budget_seconds_per_condition": 20.0,
        "population_size": 10,
        "destroy_fraction": 0.2,
        "max_ls_iterations": 20,
        "priced_local_search": True,
        "population_acceptance": "all",
    }
    for key, value in expected.items():
        if config.get(key) != value:
            raise ValueError(f"Direct D/R Debug config mismatch for {key}: {config.get(key)!r}")

    instance_path = ROOT / config["instance_path"]
    if not instance_path.is_file():
        raise FileNotFoundError(f"Debug instance is missing: {instance_path}")
    if config.get("instance_sha256") and sha256_file(instance_path) != config["instance_sha256"]:
        raise ValueError("Debug instance bytes differ from the prepared Direct D/R manifest")

    smoke_path = source / "smoke.json"
    if not smoke_path.is_file() or read_json(smoke_path).get("all_passed") is not True:
        raise ValueError("Direct D/R Smoke must be complete and all_passed before Portfolio Full Solve")

    candidate_manifest = source / "candidates.json"
    candidate_hash = sha256_file(candidate_manifest)
    cross_manifest = read_json(cross_dir / "manifest.json")
    cross_summary = read_json(cross_dir / "summary.json")
    if cross_manifest.get("protocol") != "rrce_direct_cross_v1":
        raise ValueError("Expected rrce_direct_cross_v1 manifest")
    if cross_manifest.get("candidate_manifest_sha256") != candidate_hash:
        raise ValueError("Cross Probe and Direct D/R candidate manifest do not match")
    recorded_source = Path(cross_manifest.get("source_run", "")).resolve()
    if recorded_source != source:
        raise ValueError("Cross Probe was not produced from the supplied Direct D/R source directory")
    if cross_summary.get("planned_cells") != 90 or cross_summary.get("valid_cells") != 90:
        raise ValueError("Expected a complete 90/90 Direct D/R Cross Probe")
    if any(not item.get("valid") for item in cross_manifest.get("candidates", {}).values()):
        raise ValueError("Cross Probe manifest records an invalid candidate registration")

    records = read_json(candidate_manifest)
    required = set(GENERATED_NAMES)
    if not required.issubset(records):
        raise ValueError(f"Candidate manifest is missing: {sorted(required - set(records))}")

    return source, cross_dir, output, config, candidate_hash, cross_manifest, cross_summary


def _make_solver(config, instance):
    solver_config = ALNSConfig.enhanced(
        iterations=None,
        max_runtime_seconds=float(config["search_budget_seconds_per_condition"]),
        random_seed=int(config["seed"]),
        priced_local_search=True,
        local_search_max_iterations=int(config["max_ls_iterations"]),
        segment_length=10,
        destroy_fraction=float(config["destroy_fraction"]),
    )
    return DirectDROperatorSolver(
        instance,
        constructor="spatial_sort",
        config=solver_config,
        population_size=int(config["population_size"]),
        diversity_weight=float(config["diversity_weight"]),
        quality_gap=float(config["quality_gap"]),
        acceptance_mode=config["population_acceptance"],
    )


def _run_condition(label, pairs, source, config, instance):
    condition_started = perf_counter()
    proxies = {}
    solver = None
    try:
        proxies = load_direct_candidate_proxies(
            source,
            ROOT,
            float(config["candidate_timeout_ms"]),
        )
        solver = _make_solver(config, instance)
        register_direct_candidates(solver, proxies)
        solver.set_pairs(list(pairs))
        setup_seconds = perf_counter() - condition_started

        solve_started = perf_counter()
        result = solver.solve()
        end_to_end_seconds = perf_counter() - condition_started
        verified = solver.solution_evaluator.evaluate(result.best_solution)
        solution_valid = solver._is_valid_full_solution(result.best_solution)
        exact_check = (
            math.isfinite(verified.makespan)
            and math.isclose(
                verified.makespan,
                result.best_evaluation.makespan,
                rel_tol=1e-9,
                abs_tol=1e-9,
            )
        )

        history = list(result.iteration_history)
        selected_counts = Counter(
            item.get("selection_action") for item in history if item.get("selection_action")
        )
        pair_stats = getattr(solver, "deployment_stats", {})
        missing_pair_calls = [
            solver.key(pair) for pair in pairs
            if pair_stats.get(solver.key(pair), {}).get("calls", 0) < 1
        ]

        row = {
            "condition": label,
            "pairs": [list(pair) for pair in pairs],
            "selection_mode": "existing_pair_portfolio_equal_initial_weights",
            "budget_seconds": float(config["search_budget_seconds_per_condition"]),
            "budget_scope": "search_only; population initialization and candidate validation are separately recorded",
            "budget_boundary": "generation_atomic",
            "seed": int(config["seed"]),
            "instance_id": "development/HV-GEOM/R2_T20_0",
            "makespan": verified.makespan,
            "verified_makespan": verified.makespan,
            "per_robot_costs": list(verified.per_robot_costs),
            "initial_makespan": result.initial_makespan,
            "solution_valid": solution_valid,
            "exact_check": exact_check,
            "termination_reason": result.termination_reason,
            "runtime_seconds": result.runtime_seconds,
            "end_to_end_seconds": end_to_end_seconds,
            "setup_seconds": setup_seconds,
            "budget_overrun_seconds": max(
                0.0, result.runtime_seconds - float(config["search_budget_seconds_per_condition"])
            ),
            "iterations_completed": result.iterations_completed,
            "generations_completed": result.generations_completed,
            "generations_attempted": result.generations_attempted,
            "incomplete_iterations": result.incomplete_iterations,
            "population_initialization_seconds": result.population_initialization_seconds,
            "timing_breakdown_seconds": result.timing_breakdown_seconds,
            "population_history": result.population_history,
            "selected_pair_counts": dict(selected_counts),
            "pair_stats": pair_stats,
            "pair_weights_final": getattr(solver, "pair_weights", {}),
            "unselected_pairs": missing_pair_calls,
            "pair_trace": [
                {
                    key: item.get(key)
                    for key in (
                        "iteration", "generation", "parent_index", "destroy", "repair",
                        "selection_action", "accepted", "candidate_makespan",
                        "candidate_delta", "best_makespan", "score_raw",
                        "score_effective", "fallback_used", "elapsed_seconds",
                    )
                }
                for item in history
            ],
            "generated_operator_execution": getattr(result, "generated_operator_execution", {}),
            "fallback_events": list(result.fallback_events),
            "final_population_routes": result.final_population_routes,
            "route_dp_statistics": solver.route_dp.statistics(),
            "insertion_pricer_statistics": solver.insertion_pricer.statistics(),
            "llm_requests": 0,
        }
        issues = generation_protocol_issues(row)
        if missing_pair_calls:
            issues.append(f"one or more allowed pairs were not sampled: {missing_pair_calls}")
        row["protocol_issues"] = issues
        row["valid"] = not issues
        return row
    except Exception as exc:
        return {
            "condition": label,
            "pairs": [list(pair) for pair in pairs],
            "valid": False,
            "error": f"{type(exc).__name__}: {exc}",
            "llm_requests": 0,
        }
    finally:
        for proxy in proxies.values():
            proxy.close()


def _write_report(output: Path, summary: dict):
    lines = [
        "# RRCE Direct D/R Portfolio v1",
        "",
        f"- Instance: `{summary['instance_id']}`",
        f"- Seed: `{summary['seed']}`",
        f"- Search budget: `{summary['budget_seconds']:.1f}` seconds per condition",
        "- Budget boundary: Generation-Atomic",
        "- LLM requests: 0",
        "- Scope: single-instance, single-seed Debug; exploratory only",
        "",
        "| Condition | Makespan | Children | Generations | Search (s) | Setup (s) | Valid |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for row in summary["conditions"]:
        if row.get("valid"):
            lines.append(
                f"| {row['condition']} | {row['makespan']:.3f} | "
                f"{row['iterations_completed']} | {row['generations_completed']} | "
                f"{row['runtime_seconds']:.3f} | {row['setup_seconds']:.3f} | True |"
            )
        else:
            lines.append(
                f"| {row['condition']} | — | — | — | — | — | False |"
            )
    lines += [
        "",
        "## Interpretation boundary",
        "",
        "This run compares fixed and adaptive D/R pair sets inside the same Population LNS. "
        "The three-pair arm uses only the native Manual, Seeded and Novel pairs; the nine-pair "
        "arm allows every cross-parent combination. Both portfolio arms use the existing "
        "PairPortfolioSolver equal-initial-weight exploration and online pair reward update. "
        "No compatibility-graph prior, upper-level EA, new LLM generation, or additional "
        "instance/seed is used in this phase.",
        "",
        "Population initialization is outside the nominal search timer under the existing solver "
        "contract and is reported separately. Once a generation starts, all frozen parents are "
        "evaluated before the deadline is checked. Budget overshoot is reported, not hidden.",
        "",
        "A condition is marked invalid if any generation is incomplete, a generated operator "
        "falls back, exact verification fails, or an allowed pair is never sampled. Invalid "
        "conditions must not be used to claim generated-operator performance.",
        "",
    ]
    (output / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")


def run(source: Path, cross_dir: Path, output: Path):
    source, cross_dir, output, config, candidate_hash, cross_manifest, cross_summary = (
        _validate_inputs(source, cross_dir, output)
    )
    instance_path = ROOT / config["instance_path"]
    instance = load_instance(instance_path)
    if instance.robot_count != 2 or instance.task_count != 20:
        raise ValueError(
            f"Expected R2_T20_0 (2 robots, 20 tasks), got "
            f"{instance.robot_count} robots / {instance.task_count} tasks"
        )

    output.mkdir(parents=True, exist_ok=False)
    (output / "conditions").mkdir()
    manifest = {
        "protocol": "rrce_direct_dr_portfolio_v1",
        "source_branch_reference": "refactor/v3-independent-controller",
        "source_dir": str(source),
        "source_candidate_manifest_sha256": candidate_hash,
        "cross_probe_dir": str(cross_dir),
        "cross_probe_manifest_sha256": sha256_file(cross_dir / "manifest.json"),
        "cross_probe_summary": {
            "planned_cells": cross_summary["planned_cells"],
            "valid_cells": cross_summary["valid_cells"],
        },
        "instance_id": "development/HV-GEOM/R2_T20_0",
        "instance_sha256": sha256_file(instance_path),
        "seed": config["seed"],
        "budget_seconds_per_condition": config["search_budget_seconds_per_condition"],
        "population_size": config["population_size"],
        "destroy_fraction": config["destroy_fraction"],
        "priced_local_search": config["priced_local_search"],
        "local_search_max_iterations": config["max_ls_iterations"],
        "generation_boundary": "finish_started_generation_then_check_deadline",
        "pair_selection": "existing PairPortfolioSolver; equal initial weights; untried-pair exploration; 10% random exploration; segment reward update",
        "compatibility_graph_prior": False,
        "upper_level_evolution": False,
        "llm_requests": 0,
        "conditions": [
            {"label": label, "pairs": [list(pair) for pair in pairs]}
            for label, pairs in build_conditions()
        ],
    }
    write_json(output / "manifest.json", manifest)

    rows = []
    for label, pairs in build_conditions():
        print(f"Running {label} ({len(pairs)} allowed pair(s)) ...", flush=True)
        row = _run_condition(label, pairs, source, config, instance)
        rows.append(row)
        write_json(output / "conditions" / f"{label}.json", row)
        status = "valid" if row.get("valid") else "INVALID"
        if row.get("valid"):
            print(
                f"  {status}: makespan={row['makespan']:.3f}, "
                f"children={row['iterations_completed']}, "
                f"search={row['runtime_seconds']:.3f}s",
                flush=True,
            )
        else:
            print(f"  {status}: {row.get('error') or row.get('protocol_issues')}", flush=True)

    summary = {
        "protocol": "rrce_direct_dr_portfolio_v1",
        "status": "complete" if all(row.get("valid") for row in rows) else "incomplete",
        "instance_id": "development/HV-GEOM/R2_T20_0",
        "seed": config["seed"],
        "budget_seconds": config["search_budget_seconds_per_condition"],
        "llm_requests": 0,
        "conditions": rows,
    }
    write_json(output / "summary.json", summary)
    _write_report(output, summary)
    print(f"Portfolio run {summary['status']}: {output}", flush=True)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--cross", type=Path, default=DEFAULT_CROSS)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    run(args.source, args.cross, args.output)


if __name__ == "__main__":
    main()
