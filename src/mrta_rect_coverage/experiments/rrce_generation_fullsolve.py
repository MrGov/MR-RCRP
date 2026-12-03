"""RRCE frozen-cohort Generation-Atomic Full Solve validation (seven runs, no LLM).

Run from the project root using the existing mrta_env environment.
Only a fresh output directory is written; historical archives are read-only.
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import shutil
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

LABELS = ("manual", "r1_c1", "r2_c4", "r1_c4", "cross_d3_r2",
          "refine_repair", "refine_destroy")
INSTANCE_ID = "development/HV-GEOM/R2_T20_0"
SEED = 23
BUDGET = 20.0
MANUAL_PAIR = ["bottleneck_route_destroy", "regret_k_insertion"]
ALLOWED_DRIFT = {
    "src/mrta_rect_coverage/experiments/structural_evolution_v3.py",
    "src/mrta_rect_coverage/heuristics/alns_solver.py",
    "src/mrta_rect_coverage/heuristics/population_alns.py",
    "src/mrta_rect_coverage/heuristics/structural_search.py",
}
# Exact bytes from the supplied completed SinglePair and Cross Probe v2 archives.
FROZEN_FILES = {
    "archive.json": "169106315e4cba7816d012b825593667581d390982724a6e3bea20f22c594dfd",
    "config.json": "aedca2c59d4506cc58970fae9a6a7e19f4f7e5d7aeb70fb458120c8ce02f50f0",
    "development/cross_d3_r2.json": "fb4a1900f3ac0f3030b5cca2f5b29914abebd8f7f738a58ef54a7f7443090d92",
    "development/manual.json": "b1816522410224b29825b185b6881ae2f5b82047c8adbb04b13396028bd06183",
    "development/r1_c1.json": "8c4caf5e0cf6a573da542041ade3c4faa4e876a68a06c9f43999ed07a955e19a",
    "development/r1_c4.json": "26ac3033768a4356ee82e3f4b594769499ad4371812467f1c57b87824fa7a582",
    "development/r2_c4.json": "caa2984e1bc2ad04f0aaf9d2bcae4a4a5e89304dc0adb5cfc692379f2569e744",
    "development/refine_destroy.json": "4192d6b3edbbfca834f9aea45b5d88532f4abe9d7394c9eb6109037868376570",
    "development/refine_repair.json": "be6bf9bf442a199bd68753ba77685e767f96fd3c41f1cd6321b5536750992d42",
    "entries.json": "7091e860aff33153d82442d03cb8557c5273f4a061caa64a89bb7add6eb8bff7",
    "rrce_manifest.json": "4cc3f53f56b392d9108bdc2a5898e0dce4dc6b18e60ebd102018df683e260ae2",
    "source_hashes.json": "4308a2a683a6a5eaa975a77e54174523868c57bc8cdbac353a272a2bdfda2a03",
    "sources/cross_d3_r2/candidate.py": "796e36fbe2dcd7729e413cb3f5be21c3766435164ea5e2c26e2295eb36f22ed1",
    "sources/cross_d3_r2/policy.py": "a3d7a4ffc15bdf9f26ae56d28380485f746386a52c4840422756240ebc7dfa1a",
    "sources/manual_1.py": "fbbdc09a6f9ed5738344a34951416e8d705f96881418dfe3f099f44af0e2c5d1",
    "sources/r1_c1/candidate.py": "fcec329671cfb1ed9d958ee9a14886b07d80a426b7e3149367daf2e9395461b0",
    "sources/r1_c1/policy.py": "c8a7b0c65166b4faa1075b33eae2534fda3991b0048740a9f69589657f83a463",
    "sources/r1_c4/candidate.py": "0ba07dd8596cc1299bd883a666862f87c9b0f10d9f5d3bbc86fda57d951daf9e",
    "sources/r1_c4/policy.py": "9855700926b8870b789e0178c12fafdb1a4650a884c987b98d6adec75f73b5d5",
    "sources/r2_c4/candidate.py": "bc1b809e09d3cfcb7c53ed8ebd9e3220585fb5c058675d7ef338bbf2d58038c5",
    "sources/r2_c4/policy.py": "cc6846439e6d74476604d35a26acd537f34f17f1ba66e50051f7ab6a365c83ca",
    "sources/refine_destroy/candidate.py": "c61190f9e20e1d6e0f21d0a40a2b694f83a1271a1ef4fceabfd6ee10425c385f",
    "sources/refine_destroy/policy.py": "7f64ae77003fb2593dd94230689ce3e2a351856e6ec79befc2e0371ae77fc641",
    "sources/refine_repair/candidate.py": "78c86564065122186bf04f2b354fb4e644686d527c0aefecd600f336f273e4cd",
    "sources/refine_repair/policy.py": "90cca4985a54b93a93b0d2b4b0e0f4d5722e17f7169abd22b0617e209b5e5fb2",
    "summary.json": "aa9721a620fb1a56a81a233f990cd153e5ac0983a1c71db540064b178bfe8c7a"
}
PROBE_V2_MANIFEST_HASH = '59d125a5a9c3abc66a84d977a25cd131de3bdbff1e23528bebd15f0cc4e3e53d'


def read(path):
    return Path(path).read_text(encoding="utf-8")


def load(path):
    return json.loads(read(path))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False),
                   encoding="utf-8")
    tmp.replace(path)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_frozen(old, probe, current_hashes):
    """Verify the actual historical bytes; never re-label an old solve as new."""
    for relative, expected in FROZEN_FILES.items():
        path = old / relative
        require(path.is_file() and sha(path) == expected,
                f"Frozen file missing or changed: {path}")
    require(sha(probe / "manifest.json") == PROBE_V2_MANIFEST_HASH,
            "Cross Probe v2 manifest differs from the reviewed archive")
    cfg = load(old / "config.json")
    entries = load(old / "entries.json")
    archive = load(old / "archive.json")
    old_manifest = load(old / "rrce_manifest.json")
    old_hashes = load(old / "source_hashes.json")
    v2 = load(probe / "manifest.json")
    require(old_manifest["protocol"] == "rrce_singlepair_v1"
            and old_manifest["source_hashes"] == old_hashes
            and old_manifest["config"] == cfg
            and load(old / "summary.json")["status"] == "complete",
            "Historical SinglePair protocol mismatch")
    require(v2["protocol"] == "rrce_cross_probe_v2"
            and v2["source_probe_hashes"] == old_manifest["inputs"]["probe"],
            "Cross Probe v2 and SinglePair do not share the same frozen panel")
    require(set(old_hashes) == set(v2["source_hashes"]) == set(current_hashes),
            "Host source-file closure changed")
    drift = sorted(p for p in old_hashes if old_hashes[p] != current_hashes[p])
    require(set(drift) == ALLOWED_DRIFT,
            f"Expected exactly the four reviewed host changes; found: {drift}")
    mismatches = sorted(p for p in current_hashes if current_hashes[p] != v2["source_hashes"][p])
    require(not mismatches,
            f"Current host differs from successful Cross Probe v2: {mismatches}. "
            "Do not edit recorded hashes to bypass this check.")
    require(cfg["evaluation_engine"] == "population_racing_v3"
            and cfg["development"] == [INSTANCE_ID] and cfg["seeds"] == [SEED]
            and cfg["seconds_per_task"] == 1.0 and cfg["population_size"] == 10
            and cfg["population_acceptance"] == "all"
            and cfg["racing"]["mode"] == "debug" and cfg["racing"]["debug_skip_reserved"]
            and cfg["control_manual_pair_index"] == 1
            and cfg["beam_width"] == 3 and cfg["price_cap"] == 80000,
            "Historical debug configuration does not match the authorized run")
    require(len(entries["development"]) == 1, "Expected one development instance")
    entry = entries["development"][0]
    require(entry["instance_id"] == INSTANCE_ID and entry["n_tasks"] == 20
            and entry["n_robots"] == 2, "Unexpected instance")
    require(set(old_manifest["candidates"]) == set(LABELS[1:]), "Candidate cohort changed")
    require(archive["manual_1"]["pair"] == MANUAL_PAIR
            and sha(old / "sources/manual_1.py") == archive["manual_1"]["hash"],
            "Manual source identity changed")
    prior = {}
    for label in LABELS:
        group = load(old / "development" / f"{label}.json")
        expected_pair = MANUAL_PAIR if label == "manual" else [label + ":destroy", label + ":repair"]
        require(group["valid"] and len(group["rows"]) == 1
                and group["pairs"] == [expected_pair], f"Invalid historical group: {label}")
        row = group["rows"][0]
        require(row["valid"] and row["error"] is None and row["pairs"] == [expected_pair]
                and row["instance_id"] == INSTANCE_ID and row["seed"] == SEED
                and row["budget_seconds"] == BUDGET, f"Historical solve mismatch: {label}")
        prior[label] = {k: row[k] for k in ("makespan", "initial", "solve_seconds", "end_to_end_seconds",
                                           "overshoot_seconds", "iterations", "generations_completed",
                                           "generations_attempted", "incomplete_iterations")}
        if label == "manual":
            continue
        record = archive[label]
        require(record["id"] == label and record["origin"] == "llm" and record["valid"]
                and record["evaluation_status"] == "fully_evaluated" and record["pair"] == expected_pair,
                f"Historical candidate identity mismatch: {label}")
        require(record["operation"] == old_manifest["candidates"][label]["operation"]
                and record["parents"] == old_manifest["candidates"][label]["parents"],
                f"Historical lineage mismatch: {label}")
        for file, key in (("policy.py", "policy_hash"), ("candidate.py", "hash")):
            require(sha(old / "sources" / label / file) == record[key],
                    f"Archived candidate byte hash mismatch: {label}/{file}")
        if label in v2["artifacts"]:
            require(record["hash"] == v2["artifacts"][label]["hash"]
                    and record["policy_hash"] == v2["artifacts"][label]["policy_hash"],
                    f"Cross Probe v2 native candidate mismatch: {label}")
    return cfg, entries, archive, old_manifest, prior, drift


def assess_generation_protocol(row):
    """Reject partial/failed searches as ranking-eligible, even if a best route exists."""
    issues = []
    def check(ok, message):
        if not ok:
            issues.append(message)
    check(row.get("termination_reason") == "time", "termination was not normal time expiry")
    check(row.get("solution_valid") is True, "invalid solution")
    check(row.get("exact_check") is True, "exact makespan check failed")
    check(row.get("incomplete_iterations") == 0, "incomplete child(s)")
    history = row.get("population_history", [])
    check(bool(history), "no generations completed")
    check(row.get("generations_attempted") == row.get("generations_completed") == len(history),
          "generation counts differ")
    check(all(g["attempted_children"] == g["target_children"] for g in history),
          "generation contains unfinished offspring")
    check(sum(g["attempted_children"] for g in history) == row.get("iterations"),
          "child counts differ from iteration count")
    check(len(row.get("history", [])) == row.get("iterations"), "child history count differs")
    check(all(g["elapsed_seconds"] < BUDGET for g in history[:-1]),
          "another generation started after the global deadline")
    check(row.get("solve_seconds", 0.0) >= BUDGET, "search terminated before budget")
    check(row.get("kernel_budget_stops") == 0, "structural budget stop")
    check(row.get("worker_failures") == 0, "worker failure")
    check(not row.get("fallbacks"), "operator fallback")
    check(row.get("initial") == row.get("historical_initial"), "initial makespan changed")
    return issues


def solve_one(study, entry, label, pairs, prior, population_solver, make_instance):
    """Use the production V3 config, deployment and PopulationPairSolver.

    This is only the outer experiment driver, not a second solver implementation.
    Calling solve() directly exposes the existing result's LS and termination metrics
    that EvolutionV3.run_one currently does not export.
    """
    t0 = perf_counter()
    result = solver = None
    kernels, executors = {}, {}
    setup = None
    error = None
    config = None
    try:
        inst = make_instance(entry)
        config = study.config(SEED, seconds=BUDGET, iterations=None,
                              local_search_max_iterations=inst.task_count)
        require(config.priced_local_search and config.local_search_max_iterations == 20
                and config.max_runtime_seconds == BUDGET and config.iterations is None
                and config.random_seed == SEED, "Production solver configuration drift")
        solver = population_solver(
            inst, constructor=study.cfg["constructor"], config=config,
            population_size=int(study.cfg["population_size"]),
            diversity_weight=float(study.cfg["diversity_weight"]),
            quality_gap=float(study.cfg["quality_gap"]),
            acceptance_mode=study.cfg["population_acceptance"],
        )
        with ExitStack() as stack:
            kernels, executors = study.attach(solver, pairs, stack)
            setup = perf_counter() - t0
            result = solver.solve()
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    elapsed = perf_counter() - t0
    kernel_records = {name: kernel.records for name, kernel in kernels.items()}
    samples = {name: executor.samples for name, executor in executors.items()}
    row = dict(
        label=label, instance_id=entry["instance_id"], seed=SEED, pairs=pairs,
        selection_mode="adaptive", budget_seconds=BUDGET, budget_scope="search_only",
        budget_boundary="generation", setup_seconds=setup, end_to_end_seconds=elapsed,
        config=asdict(config) if config is not None else None,
        error=error, valid=False, historical_initial=prior["initial"], historical=prior,
        executors=samples, kernel_records=kernel_records,
        worker_failures=sum(x.get("status") != "success" for group in samples.values() for x in group),
        kernel_budget_stops=sum(x.get("status") == "budget_exhausted" or bool(x.get("budget_stop"))
                                for group in kernel_records.values() for x in group),
        structural_work=dict(policy_calls=sum(x.get("policy_calls", 0) for group in kernel_records.values() for x in group),
                             price_requests=sum(x.get("price_requests", 0) for group in kernel_records.values() for x in group)),
        fallback_events=list(solver.fallback_events) if solver is not None else [],
    )
    if result is None:
        row["protocol_issues"] = [error or "solver returned no result"]
        return row
    elapsed_search = result.runtime_seconds
    timing = dict(result.timing_breakdown_seconds)
    ls_seconds = timing["local_search_seconds"]
    row.update(
        makespan=result.best_evaluation.makespan, routes=result.best_solution.routes,
        initial=result.initial_makespan, solve_seconds=elapsed_search,
        overshoot_seconds=max(0.0, elapsed_search - BUDGET),
        non_search_seconds=max(0.0, elapsed - elapsed_search),
        initialization_seconds=result.initialization_seconds,
        population_initialization_seconds=result.population_initialization_seconds,
        termination_reason=result.termination_reason,
        iterations=result.iterations_completed,
        iterations_attempted=result.iterations_completed + result.incomplete_iterations,
        incomplete_iterations=result.incomplete_iterations,
        incomplete_iteration_records=result.incomplete_iteration_records,
        generations_completed=result.generations_completed,
        generations_attempted=result.generations_attempted,
        population_size_effective=result.effective_population_size,
        population_history=result.population_history, history=result.iteration_history,
        timing_breakdown_seconds=timing, ls_seconds=ls_seconds,
        ls_share_of_search=ls_seconds / elapsed_search if elapsed_search > 0 else None,
        children_per_second=result.iterations_completed / elapsed_search if elapsed_search > 0 else None,
        dp=solver.route_dp.statistics(), pricing=solver.insertion_pricer.statistics(),
        pair_stats=solver.deployment_stats, fallbacks=result.fallback_events,
        final_population_routes=result.final_population_routes,
    )
    # Diagnostic verification runs outside the timed solve and outside end_to_end_seconds.
    verify_started = perf_counter()
    try:
        row["solution_valid"] = solver._is_valid_full_solution(result.best_solution)
        exact = solver.solution_evaluator.evaluate(result.best_solution).makespan
        row["verified_makespan"] = exact
        row["exact_check"] = math.isfinite(exact) and exact > 0 and math.isclose(
            exact, row["makespan"], rel_tol=1e-9, abs_tol=1e-9)
    except Exception as exc:
        row["exact_check"] = False
        row["verification_error"] = f"{type(exc).__name__}: {exc}"
    row["verification_seconds"] = perf_counter() - verify_started
    issues = assess_generation_protocol(row)
    if error:
        issues.append(error)
    row["protocol_issues"] = issues
    row["valid"] = not issues
    return row


def summarize(rows):
    manual = rows[0]
    base = manual.get("makespan") if manual["valid"] else None
    fields = ("label", "valid", "error", "protocol_issues", "makespan", "initial", "solve_seconds",
              "end_to_end_seconds", "overshoot_seconds", "generations_completed", "generations_attempted",
              "iterations", "iterations_attempted", "incomplete_iterations", "termination_reason",
              "children_per_second", "ls_seconds", "ls_share_of_search", "worker_failures", "kernel_budget_stops")
    result = []
    for row in rows:
        item = {key: row.get(key) for key in fields}
        old = row["historical"]
        item["old_protocol_makespan"] = old["makespan"]
        item["old_protocol_iterations"] = old["iterations"]
        item["old_protocol_incomplete_iterations"] = old["incomplete_iterations"]
        item["old_protocol_solve_seconds"] = old["solve_seconds"]
        item["old_protocol_overshoot_seconds"] = old["overshoot_seconds"]
        item["old_protocol_generations_completed"] = old["generations_completed"]
        if base is not None and row["valid"]:
            relative = (row["makespan"] - base) / base
            item["relative_to_new_manual"] = relative
            # Exact V3 group score specialized to one instance and one seed.
            item["score"] = relative + 0.1 * max(0.0, relative)
        else:
            item["relative_to_new_manual"] = item["score"] = None
        result.append(item)
    complete = len(rows) == len(LABELS) and all(row["valid"] for row in rows)
    eligible = [r for r in result if r["label"] != "manual" and r["score"] is not None]
    best = min((r["score"] for r in eligible), default=None) if complete else None
    return dict(protocol="rrce_generation_atomic_fullsolve_v1", status="complete" if complete else "incomplete",
                llm_calls=0, instance_id=INSTANCE_ID, seed=SEED, budget_seconds=BUDGET,
                rows=result, best_generated_by_score=[r["label"] for r in eligible if r["score"] == best] if best is not None else [],
                scope="Seven fixed-pair Population Full Solves; no racing, pruning, portfolio or new LLM requests.",
                comparison_note="Old protocol results are context only. Fitness uses the new manual baseline.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old-run-dir", type=Path, default=Path("outputs/structural_population/rrce_singlepair_001"))
    parser.add_argument("--probe-v2-dir", type=Path, default=Path("outputs/structural_population/rrce_cross_v2_001"))
    parser.add_argument("--output-dir", type=Path, default=Path("outputs/structural_population/rrce_generation_fullsolve_001"))
    parser.add_argument("--check-only", action="store_true", help="Verify input and host hashes without writing or solving")
    args = parser.parse_args(argv)
    from .structural_evolution_v3 import ROOT, DATA, SOURCE_FILES, EvolutionV3, instance, verify_source_hashes
    from ..heuristics.alns_solver import ALNSSolver
    from ..heuristics.population_alns import PopulationPairSolver
    from ..heuristics.structural_search import MANUAL_PAIRS
    from ..llm.operator_evolution.structural_policy import validate_score_source, assemble_score_source
    old, probe, out = ((ROOT / p).resolve() for p in (args.old_run_dir, args.probe_v2_dir, args.output_dir))
    require(out.is_relative_to(ROOT) and out != ROOT, "Output must be inside project root")
    require(all(not out.is_relative_to(p) and not p.is_relative_to(out) for p in (old, probe)),
            "Output must be independent of historical inputs")
    require(not out.exists(), f"Output exists: {out}. Choose a new directory; no resume.")
    current = {relative: sha(ROOT / relative) for relative in SOURCE_FILES}
    cfg, entries, archive, old_manifest, prior, drift = verify_frozen(old, probe, current)
    entry = entries["development"][0]
    require(sha(DATA / entry["path"]) == entry["sha256"], "Dataset instance hash changed")
    require(list(MANUAL_PAIRS[cfg["control_manual_pair_index"]]) == MANUAL_PAIR,
            "Current production manual pair changed")
    manual_source = "\n".join(inspect.getsource(getattr(ALNSSolver, "_" + method)) for method in MANUAL_PAIR)
    require(manual_source == read(old / "sources/manual_1.py"), "Manual operator code changed")
    for label in LABELS[1:]:
        folder = old / "sources" / label
        policy = read(folder / "policy.py")
        validate_score_source(policy)
        require(assemble_score_source(policy) == read(folder / "candidate.py"),
                f"Candidate assembly mismatch: {label}")
    # Verify the selected dataset entry against the current dataset manifest before writing.
    lookup = {item["instance_id"]: item for item in load(DATA / "manifest.json")["entries"]}
    require({role: [lookup[name] for name in cfg[role]] for role in ("development", "reserved")} == entries,
            "Current dataset manifest differs from the historical run")
    print(json.dumps(dict(stage="preflight_passed", cohort=list(LABELS), source_drift=drift,
                          instance=INSTANCE_ID, seed=SEED, budget=BUDGET, llm_calls=0)), flush=True)
    if args.check_only:
        return 0
    # Keep the original algorithm configuration; only the output path changes.
    cfg = dict(cfg, output_dir=out.relative_to(ROOT).as_posix())
    with TemporaryDirectory() as temp:
        config_path = Path(temp) / "config.json"
        write(config_path, cfg)
        study = EvolutionV3(config_path)
    require(study.entries == entries, "V3 selected entries differ from the frozen cohort")
    study.seed()
    for label in LABELS[1:]:
        source_dir = old / "sources" / label
        dest = out / "sources" / label
        dest.mkdir()
        for filename in ("policy.py", "candidate.py"):
            shutil.copyfile(source_dir / filename, dest / filename)
        record = dict(archive[label])
        record.pop("group", None)
        record.update(policy_source=(dest / "policy.py").relative_to(ROOT).as_posix(),
                      source=(dest / "candidate.py").relative_to(ROOT).as_posix(),
                      evaluation_status="frozen_for_validation")
        require(sha(ROOT / record["source"]) == record["hash"]
                and sha(ROOT / record["policy_source"]) == record["policy_hash"], "Copied candidate mismatch")
        study.archive[label] = record
    study.persist()
    require(not study.ledger, "Unexpected LLM requests in new run")
    write(out / "requests.json", [])
    write(out / "rrce_manifest.json", dict(
        protocol="rrce_generation_atomic_fullsolve_v1", script_hash=sha(__file__),
        historical_run=str(old), cross_probe_v2=str(probe), historical_input_hashes=FROZEN_FILES,
        cross_probe_v2_manifest_hash=PROBE_V2_MANIFEST_HASH, historical_source_hashes=old_manifest["source_hashes"],
        source_hashes=current, source_drift=drift, candidates=old_manifest["candidates"],
        config=cfg, cohort=list(LABELS), budget_boundary="generation", nominal_search_seconds=BUDGET,
        execution="one direct call to production PopulationPairSolver.solve per label; reuse V3 config and attach",
        llm_calls=0, reserved_executed=False, no_racing=True, no_resume=True,
    ))
    rows = []
    for label in LABELS:
        verify_source_hashes(SOURCE_FILES, current)
        require(not study.ledger, "Unexpected LLM ledger")
        pairs = study._pairs_for_label(label)
        require(pairs == [MANUAL_PAIR if label == "manual" else [label + ":destroy", label + ":repair"]],
                f"Unexpected deployment pair: {label}")
        print(json.dumps(dict(stage="start", label=label, index=len(rows)+1, total=len(LABELS))), flush=True)
        row = solve_one(study, entry, label, pairs, prior[label], PopulationPairSolver, instance)
        verify_source_hashes(SOURCE_FILES, current)
        rows.append(row)
        write(out / "solves" / f"{label}.json", row)
        write(out / "summary.json", summarize(rows))
        print(json.dumps(dict(stage="finished", label=label, valid=row["valid"], makespan=row.get("makespan"),
                              seconds=row.get("solve_seconds"), generations=row.get("generations_completed"),
                              issues=row["protocol_issues"]), ensure_ascii=False), flush=True)
    require(not study.ledger, "Unexpected LLM ledger")
    report = summarize(rows)
    write(out / "summary.json", report)
    print(json.dumps(dict(stage="complete", status=report["status"], output=str(out), llm_calls=0)), flush=True)
    return 0 if report["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
