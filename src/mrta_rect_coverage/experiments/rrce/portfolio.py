"""Four-condition Direct D/R Portfolio Full Solve validation.

This is the first multi-pair Population LNS validation stage. It deliberately
uses the existing equal-initialized PairPortfolioSolver roulette policy; the
compatibility graph is not yet used to bias weights.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
import subprocess
import traceback
from dataclasses import asdict
from pathlib import Path
from time import perf_counter

from ...core.instance_loader import load_instance
from ...core.dp_evaluator import RouteDPEvaluator
from ...core.solution_evaluator import MultiRobotSolutionEvaluator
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
DEFAULT_OUTPUT = ROOT / "outputs/rrce_portfolio_v1_1_001"
PROTOCOL = "rrce_direct_dr_portfolio_v1_1"
INSTANCE_SHA = "80d26e9d030281a1df1fd93af043752434969b2bdb20237ce31f85b5cfb37e4b"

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


# Observe the existing solver; never select operators, award credit or run LS here.
STAGES = ("destroy_seconds", "partial_evaluation_seconds", "repair_seconds", "ls_seconds")


class ObservedDirectSolver(DirectDROperatorSolver):
    """Portfolio-only instrumentation using the existing search hooks."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.observed_children = []
        self.weight_history = []
        self.pending = None
        self.initial_population_routes = []
        original = self.solution_evaluator.evaluate_partial

        def observe_partial(solution):
            started = perf_counter()
            try:
                return original(solution)
            finally:
                if self.pending is not None:
                    self.pending["partial_evaluation_seconds"] = perf_counter() - started

        self.solution_evaluator.evaluate_partial = observe_partial

    def set_pairs(self, pairs):
        super().set_pairs(pairs)
        self.weight_history = [{"after_child": 0, "weights": dict(self.pair_weights)}]

    def _initialize_population(self):
        population, base_makespan = super()._initialize_population()
        self.initial_population_routes = [
            [list(route) for route in individual.solution.routes] for individual in population
        ]
        return population, base_makespan

    def _select_operators(self, context):
        selected = super()._select_operators(context)
        self.pending = {"iteration": len(self.observed_children) + 1,
                        "selection_action": self._selected_pair, "worker_calls": []}
        return selected

    def _execute_external(self, external_fn, args):
        starts = getattr(external_fn, "process_starts", 0)
        outcome = super()._execute_external(external_fn, args)
        if self.pending is not None:
            self.pending["worker_calls"].append({
                "operator_type": external_fn.operator_type,
                "candidate": external_fn.path.stem,
                "status": outcome.status,
                "error_message": outcome.error_message,
                "wall_time_ms": outcome.wall_time_ms,
                "runtime_ms": outcome.runtime_ms,
                "startup_ms": outcome.startup_ms,
                "process_started": getattr(external_fn, "process_starts", 0) > starts,
                "execution_stages": outcome.execution_stages,
            })
        return outcome

    def _run_local_search(self, solution, *, max_iterations=None):
        started = perf_counter()
        try:
            return super()._run_local_search(solution, max_iterations=max_iterations)
        finally:
            if self.pending is not None:
                self.pending["ls_seconds"] = perf_counter() - started

    def _record_operator_time(self, group, name, seconds):
        super()._record_operator_time(group, name, seconds)
        if self.pending is not None:
            self.pending[group + "_seconds"] = seconds

    def _update_operator_stats(self, group, name, reward):
        super()._update_operator_stats(group, name, reward)
        # PopulationPairSolver credits D, then R, after the complete child's LS.
        if group == "repair" and self.pending is not None:
            self.observed_children.append(self.pending)
            self.pending = None

    def _update_weights(self):
        super()._update_weights()
        self.weight_history.append({"after_child": len(self.observed_children),
                                    "weights": dict(self.pair_weights)})


def summarize_pairs(pairs, history, deployment_stats):
    """Distinguish admission, positive credit and fallback; not survivor credit."""
    result = {}
    for d, r in pairs:
        key = d + "|" + r
        raw = deployment_stats[key]
        rows = [h for h in history if h["selection_action"] == key]
        clean = [h for h in rows if not h["fallback_used"]]
        totals = {stage: sum(h[stage] for h in rows) for stage in STAGES}
        result[key] = {
            "attempts": raw["attempts"], "calls": raw["calls"],
            "reward": raw["reward"],
            "positive_reward_count": raw["accepted"],
            "credited_global_best_count": raw["best"],
            "admitted_count": sum(bool(h["accepted"]) for h in rows),
            "fallback_child_count": len(rows) - len(clean),
            "valid_completed_count": len(clean),
            "stage_seconds_total": totals,
            "stage_seconds_mean": {k: v / len(rows) if rows else None for k, v in totals.items()},
            "valid_stage_seconds_mean": {
                k: sum(h[k] for h in clean) / len(clean) if clean else None for k in STAGES},
        }
    return result


def generation_protocol_issues(row: dict) -> list[str]:
    """Cross-check trace, generation, pair counts, weight updates and budget."""
    issues = []
    def check(condition, message):
        if not condition:
            issues.append(message)

    check(row.get("termination_reason") == "time", "termination was not normal time expiry")
    check(row.get("solution_valid") is True, "best solution failed the host feasibility check")
    check(row.get("exact_check") is True, "fresh uncached exact makespan check failed")
    check(row.get("incomplete_iterations") == 0, "one or more child iterations were incomplete")
    check(not row.get("fallback_events"), "one or more generated-operator fallbacks occurred")
    generations = row.get("population_history") or []
    trace = row.get("pair_trace") or []
    n = row.get("iterations_completed", -1)
    budget = row.get("budget_seconds", math.inf)
    check(bool(generations), "no generation completed")
    check(row.get("generations_attempted") == row.get("generations_completed") == len(generations),
          "generation counters differ or a generation was incomplete")
    check(all(g["attempted_children"] == g["target_children"] for g in generations),
          "a generation did not evaluate every frozen parent")
    check(sum(g["attempted_children"] for g in generations) == n == len(trace),
          "generation child totals and trace length differ")
    check(all(g["elapsed_seconds"] < budget for g in generations[:-1]),
          "another generation started after nominal search deadline")
    check(row.get("runtime_seconds", 0.0) >= budget, "search terminated before nominal search budget")
    check([h["iteration"] for h in trace] == list(range(1, n + 1)), "child indices are not contiguous")
    check(all(h["score_raw"] in (0., 1., 3., 8.) for h in trace), "unexpected raw reward")
    counts = Counter(h["generation"] for h in trace)
    check(all(counts[g["generation"]] == g["target_children"] for g in generations),
          "per-generation trace counts differ")
    keys = {d + "|" + r for d, r in row.get("pairs", [])}
    check(all(h["selection_action"] in keys and h["selection_action"] == h["destroy"] + "|" + h["repair"]
              for h in trace), "trace contains unregistered or mismatched pair")
    check(all(math.isfinite(h[k]) and h[k] >= 0 for h in trace for k in STAGES), "invalid stage timing")
    check(all(h["score_effective"] == (0.0 if h["fallback_used"] else h["score_raw"]) for h in trace),
          "pair reward/fallback attribution differs")
    check(all(c["status"] == "success" for h in trace for c in h["worker_calls"]), "worker failure")
    pair_stats = row.get("pair_stats", {})
    check(set(pair_stats) == keys, "pair statistics keys differ from deployment")
    for key in sorted(keys & set(pair_stats)):
        stats = pair_stats[key]
        selected = [h for h in trace if h["selection_action"] == key]
        check(stats["attempts"] == stats["calls"] == len(selected), f"pair call counts differ: {key}")
        check(math.isclose(stats["reward"], sum(h["score_effective"] for h in selected)), f"pair reward differs: {key}")
        check(stats["positive_reward_count"] == sum(h["score_effective"] > 0 for h in selected), f"positive reward count differs: {key}")
        check(stats["admitted_count"] == sum(h["accepted"] for h in selected), f"admission count differs: {key}")
        check(stats["credited_global_best_count"] == sum(h["score_effective"] >= 8 for h in selected), f"best count differs: {key}")
    # The independent reconstruction below checks the actual observed segment updates.
    weights = {key: 1.0 for key in keys}
    segment = int(row.get("config", {}).get("segment_length", 10))
    alpha = float(row.get("config", {}).get("reaction_factor", .2))
    expected = [{"after_child": 0, "weights": dict(weights)}]
    for stop in range(segment, len(trace) + 1, segment):
        block = trace[stop-segment:stop]
        for key in keys:
            rewards = [h["score_effective"] for h in block if h["selection_action"] == key]
            if rewards:
                weights[key] = max(.1, (1-alpha)*weights[key] + alpha*sum(rewards)/len(rewards))
        expected.append({"after_child": stop, "weights": dict(weights)})
    actual = row.get("pair_weights_history", [])
    def same_weights(a, b):
        return set(a) == set(b) and all(math.isclose(a[k], b[k], rel_tol=1e-10, abs_tol=1e-12) for k in a)
    check(len(actual) == len(expected) and all(a["after_child"] == e["after_child"] and same_weights(a["weights"], e["weights"])
          for a, e in zip(actual, expected)), "adaptive weight history differs from rewards")
    check(same_weights(row.get("pair_weights_final", {}), weights), "final pair weights differ from replay")
    # A full-worker call count must agree with the host's executor counters.
    worker_counts = Counter((c["operator_type"], c["candidate"]) for h in trace for c in h["worker_calls"])
    stored_counts = {(group, name): stat["calls"] for group, records in row.get("generated_operator_execution", {}).items()
                     for name, stat in records.items()}
    check(dict(worker_counts) == stored_counts, "worker counters differ from trace")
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
        "diversity_weight": 0.15, "quality_gap": 0.12, "candidate_timeout_ms": 1500.0,
    }
    for key, value in expected.items():
        if config.get(key) != value:
            raise ValueError(f"Direct D/R Debug config mismatch for {key}: {config.get(key)!r}")

    instance_path = ROOT / config["instance_path"]
    if not instance_path.is_file():
        raise FileNotFoundError(f"Debug instance is missing: {instance_path}")
    if sha256_file(instance_path) != INSTANCE_SHA or config.get("instance_sha256") != INSTANCE_SHA:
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
    if (cross_manifest.get("instance_sha256") != INSTANCE_SHA or
            cross_manifest.get("instance_id") != "development/HV-GEOM/R2_T20_0" or
            cross_manifest.get("remove_count") != 4 or cross_manifest.get("ls_max_iterations") != 20 or
            cross_manifest.get("candidate_timeout_ms") != config["candidate_timeout_ms"]):
        raise ValueError("Cross Probe protocol differs from current inputs")
    cross_candidates = cross_manifest.get("candidates", {})
    if set(cross_candidates) != set(GENERATED_NAMES) or any(not item.get("valid") for item in cross_candidates.values()):
        raise ValueError("Cross Probe manifest records an invalid candidate registration")
    cells = [json.loads(line) for line in (cross_dir / "cells.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    state_ids = {f"s{i:03d}" for i in range(1, 11)}
    expected_cells = {(state, d, r) for state in state_ids
                      for d in ("manual", "seeded", "novel") for r in ("manual", "seeded", "novel")}
    observed_cells = {(cell["state_id"], cell["destroy_label"], cell["repair_label"]) for cell in cells}
    if len(cells) != 90 or observed_cells != expected_cells or not all(cell.get("valid") is True for cell in cells):
        raise ValueError("Cross Probe raw cells are not a complete 90/90 balanced panel")

    records = read_json(candidate_manifest)
    required = set(GENERATED_NAMES)
    if not required.issubset(records):
        raise ValueError(f"Candidate manifest is missing: {sorted(required - set(records))}")

    for key in required:
        record = records[key]
        evidence = cross_candidates[key]
        if (record.get("sha256") != evidence.get("source_sha256") or
                record.get("file_sha256") != evidence.get("file_sha256") or not record.get("file_sha256")):
            raise ValueError(f"Candidate identity differs from Cross Probe: {key}")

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
    return ObservedDirectSolver(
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
    row = {"condition": label, "pairs": [list(pair) for pair in pairs], "valid": False,
           "llm_requests": 0, "budget_seconds": float(config["search_budget_seconds_per_condition"])}
    try:
        proxies = load_direct_candidate_proxies(source, ROOT, float(config["candidate_timeout_ms"]))
        solver = _make_solver(config, instance)
        register_direct_candidates(solver, proxies)
        solver.set_pairs(list(pairs))
        row["setup_seconds"] = perf_counter() - condition_started
        result = solver.solve()
        row["setup_and_solve_seconds"] = perf_counter() - condition_started
        # Preserve evidence before verification (including on a later error).
        row.update(
            config=asdict(solver.config), seed=int(config["seed"]),
            instance_id="development/HV-GEOM/R2_T20_0",
            selection_mode="fixed_pair" if len(pairs) == 1 else "existing_pair_portfolio_equal_initial_weights",
            budget_scope="search_only; setup and population initialization separately recorded",
            budget_boundary="generation_atomic", makespan=result.best_evaluation.makespan,
            best_routes=[list(r) for r in result.best_solution.routes],
            initial_makespan=result.initial_makespan, base_initial_makespan=result.base_initial_makespan,
            initial_population_routes=solver.initial_population_routes,
            initial_population_diagnostics=solver.initialization_diagnostics,
            termination_reason=result.termination_reason, runtime_seconds=result.runtime_seconds,
            budget_overrun_seconds=max(0.0, result.runtime_seconds-row["budget_seconds"]),
            iterations_completed=result.iterations_completed,
            generations_completed=result.generations_completed, generations_attempted=result.generations_attempted,
            incomplete_iterations=result.incomplete_iterations,
            incomplete_iteration_records=result.incomplete_iteration_records,
            population_initialization_seconds=result.population_initialization_seconds,
            initialization_seconds=result.initialization_seconds,
            effective_population_size=result.effective_population_size,
            timing_breakdown_seconds=result.timing_breakdown_seconds,
            operator_time_stats=result.operator_time_stats,
            population_history=result.population_history,
            final_population_routes=result.final_population_routes,
            generated_operator_execution=solver.generated_operator_execution,
            route_dp_calls=result.route_dp_calls, route_dp_cache_misses=result.route_dp_cache_misses,
            route_dp_statistics=solver.route_dp.statistics(),
            insertion_pricer_statistics=solver.insertion_pricer.statistics(),
            fallback_events=list(result.fallback_events),
            pair_weights_history=solver.weight_history, pair_weights_final=dict(solver.pair_weights),
            pending_observation=solver.pending,
        )
        # No extra evaluation or stage pricing is performed inside the search.
        history = list(result.iteration_history)
        row["pair_trace"] = history
        row["observed_children"] = solver.observed_children
        if len(history) != len(solver.observed_children):
            raise ValueError("Completed child observations and solver trace have different lengths")
        for h, observation in zip(history, solver.observed_children):
            if h["iteration"] != observation["iteration"] or h["selection_action"] != observation["selection_action"]:
                raise ValueError("Child observation not aligned to solver trace")
            h.update({key: observation[key] for key in (*STAGES, "worker_calls")})
        row.pop("observed_children")  # same evidence is now in pair_trace
        row["selected_pair_counts"] = dict(Counter(h["selection_action"] for h in history))
        row["pair_stats"] = summarize_pairs(pairs, history, solver.deployment_stats)
        row["unselected_pairs"] = [key for key, stats in row["pair_stats"].items() if not stats["calls"]]

        verification_started = perf_counter()
        fresh_dp = RouteDPEvaluator(solver.cost_matrix, solver.states_by_task, enable_cache=False)
        evaluator = MultiRobotSolutionEvaluator(fresh_dp, instance=instance)
        verified = evaluator.evaluate(result.best_solution)
        row.update(verified_makespan=verified.makespan, per_robot_costs=list(verified.per_robot_costs),
                   solution_valid=solver._is_valid_full_solution(result.best_solution),
                   exact_check=math.isfinite(verified.makespan) and math.isclose(
                       verified.makespan, result.best_evaluation.makespan, rel_tol=1e-9, abs_tol=1e-9),
                   verification_seconds=perf_counter()-verification_started)
        issues = generation_protocol_issues(row)
        if row["unselected_pairs"]:
            issues.append(f"Insufficient pair exploration: {row['unselected_pairs']}")
        row["protocol_issues"] = issues
        row["valid"] = not issues
    except Exception as exc:
        row.update(valid=False, error=f"{type(exc).__name__}: {exc}", traceback=traceback.format_exc())
        if solver is not None:
            row.setdefault("fallback_events", list(solver.fallback_events))
            row.setdefault("observed_children", solver.observed_children)
            row.setdefault("pending_observation", solver.pending)
            row.setdefault("generated_operator_execution", solver.generated_operator_execution)
    finally:
        cleanup_started = perf_counter()
        for proxy in proxies.values():
            try:
                proxy.close()
            except Exception as exc:
                row.setdefault("cleanup_errors", []).append(f"{type(exc).__name__}: {exc}")
                row["valid"] = False
        row["cleanup_seconds"] = perf_counter()-cleanup_started
        row["end_to_end_seconds"] = perf_counter()-condition_started
    return row


def _write_report(output: Path, summary: dict):
    lines = [
        "# RRCE Direct D/R Portfolio v1.1",
        "",
        f"- Instance: `{summary['instance_id']}`",
        f"- Seed: `{summary['seed']}`",
        f"- Search budget: `{summary['budget_seconds']:.1f}` seconds per condition",
        "- Budget boundary: Generation-Atomic",
        "- LLM requests: 0",
        "- Scope: single-instance, single-seed Debug; exploratory only",
        f"- All initial population snapshots match: {summary['initial_population_match']}",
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
        "Stage timings are observations; D/R use the original host measurements, partial evaluation and LS use adjacent wrapper timers. "
        "End-to-end includes setup, solve, verification, result assembly and worker cleanup (not file writing). "
        "Admission is not survival; positive reward counts are not admission.\n",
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
    try:
        git_head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    except (OSError, subprocess.SubprocessError):
        git_head = None
    # Record actual source bytes, not a purported immutable commit for local changes.
    package = ROOT / "src/mrta_rect_coverage"
    source_hashes = {path.relative_to(ROOT).as_posix(): sha256_file(path)
                     for path in sorted(package.rglob("*.py"))}
    manifest = {
        "protocol": PROTOCOL,
        "source_branch_reference": "refactor/v3-independent-controller",
        "git_head": git_head,
        "source_hashes": source_hashes,
        "experiment_config_sha256": sha256_file(source / "experiment_config.json"),
        "cross_cells_sha256": sha256_file(cross_dir / "cells.jsonl"),
        "cross_summary_sha256": sha256_file(cross_dir / "summary.json"),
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

    # Same seed alone is not proof of equal initialization: compare actual snapshots.
    initial = rows[0].get("initial_population_routes")
    initial_match = bool(initial) and all(r.get("initial_population_routes") == initial for r in rows)
    for row in rows:
        # A failed arm must not erase the other arms' execution evidence.
        row["initial_population_matches_manual"] = bool(initial) and row.get("initial_population_routes") == initial
        row["comparison_eligible"] = bool(row.get("valid") and rows[0].get("valid")
                                          and row["initial_population_matches_manual"])
        write_json(output / "conditions" / f"{row['condition']}.json", row)
    summary = {
        "protocol": PROTOCOL,
        "initial_population_match": initial_match,
        "status": "complete" if initial_match and all(row.get("valid") for row in rows) else "incomplete",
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
