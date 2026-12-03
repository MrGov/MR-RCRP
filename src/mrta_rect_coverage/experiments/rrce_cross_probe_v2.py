"""Replay a frozen rrce_cross_probe_v1 matrix through the production Priced LS.

No new states, instances, seeds, or LLM calls are introduced. The original v1
artifacts are read-only; all v2 outputs go to a new directory.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import math
from pathlib import Path
from statistics import mean
from time import perf_counter

from . import rrce_cross_probe as v1
from .rrce_cross_probe import probe_state, read, sha, summarize, write
from ..core.models import MultiRobotSolution
from ..llm.operator_evolution.structural_policy import validate_score_source


ALLOWED_SOURCE_DRIFT = {
    "src/mrta_rect_coverage/heuristics/alns_solver.py",
    "src/mrta_rect_coverage/heuristics/population_alns.py",
    "src/mrta_rect_coverage/heuristics/structural_search.py",
    "src/mrta_rect_coverage/experiments/structural_evolution_v3.py",
}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args(argv)

    from .structural_evolution_v3 import ROOT, SOURCE_FILES, instance
    from ..heuristics.alns_solver import ALNSConfig
    from ..heuristics.population_alns import PopulationPairSolver
    from ..heuristics.structural_search import StructuralExecutor, StructuralKernel

    probe = (ROOT / args.probe_dir).resolve()
    out = (ROOT / args.output_dir).resolve()
    if not probe.is_dir() or not probe.is_relative_to(ROOT):
        raise FileNotFoundError(f"Missing or out-of-project v1 probe directory: {probe}")
    if not out.is_relative_to(ROOT) or out == ROOT:
        raise ValueError("The v2 output must be a new directory inside the project root")
    if out.exists() or out == probe or out.is_relative_to(probe) or probe.is_relative_to(out):
        raise ValueError("Use a new output directory independent of the v1 probe")

    old = read(probe / "manifest.json")
    if old.get("protocol") != "rrce_cross_probe_v1" or old.get("source_drift"):
        raise ValueError("Expected an unchanged, completed rrce_cross_probe_v1 run")
    if sha(v1.__file__) != old["script_hash"]:
        raise ValueError("The original rrce_cross_probe.py implementation has changed")

    run = Path(old["source_run"]).resolve()
    if not run.is_dir() or not run.is_relative_to(ROOT):
        raise ValueError(f"Historical source run is missing or outside project root: {run}")
    if out == run or out.is_relative_to(run) or run.is_relative_to(out):
        raise ValueError("The v2 output must be independent of the historical source run")

    for filename, key in (
        ("config.json", "config_hash"),
        ("entries.json", "entries_hash"),
        ("development/manual.json", "manual_hash"),
    ):
        if sha(run / filename) != old[key]:
            raise ValueError(f"Historical input drift: {filename}")

    cfg = read(run / "config.json")
    archive = read(run / "archive.json")
    labels = list(old["pairs"])
    panel = read(probe / "states.json")
    original_rows = [
        json.loads(line)
        for line in (probe / "cells.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    expected = {
        (state["instance_id"], state["state_id"], destroy, repair)
        for state in panel
        for destroy in labels
        for repair in labels
    }
    observed = {
        (row["instance_id"], row["state_id"], row["destroy"], row["repair"])
        for row in original_rows
    }
    if len(original_rows) != len(expected) or observed != expected:
        raise ValueError("The v1 panel is not a complete, duplicate-free D/R matrix")
    if not all(row.get("valid") for row in original_rows):
        raise ValueError("The v1 panel contains failed cells; refusing an unbalanced replay")
    if any("seed" not in state for state in panel):
        raise ValueError("A frozen state is missing its original seed")

    current_hashes = {relative: sha(ROOT / relative) for relative in SOURCE_FILES}
    old_hashes = old["source_hashes"]
    if set(current_hashes) != set(old_hashes):
        raise ValueError("The V3 source-file closure changed since the v1 probe")
    drift = sorted(
        relative for relative in current_hashes
        if current_hashes[relative] != old_hashes[relative]
    )
    unexpected_drift = sorted(set(drift) - ALLOWED_SOURCE_DRIFT)
    if unexpected_drift:
        raise ValueError(f"Unexpected host source drift since v1: {unexpected_drift}")

    artifacts = {}
    for name in labels:
        if name not in archive:
            raise ValueError(f"Missing candidate in source archive: {name}")
        record = archive[name]
        if (
            record.get("origin") != "llm"
            or not record.get("valid")
            or record.get("evaluation_status") != "fully_evaluated"
        ):
            raise ValueError(f"{name}: expected a fully evaluated valid LLM candidate")

        resolved = {}
        for key, hash_key in (("source", "hash"), ("policy_source", "policy_hash")):
            path = (ROOT / Path(record[key].replace("\\", "/"))).resolve()
            if not path.is_relative_to(run) or not path.is_file():
                raise ValueError(f"{name}: archived {key} path is outside source run")
            if sha(path) != record[hash_key]:
                raise ValueError(f"{name}: archived {key} hash mismatch")
            resolved[key] = path

        validate_score_source(resolved["policy_source"].read_text(encoding="utf-8"))
        archived_artifact = old["artifacts"][name]
        if (
            archived_artifact.get("hash") != record["hash"]
            or archived_artifact.get("policy_hash") != record["policy_hash"]
        ):
            raise ValueError(f"{name}: v1 manifest and archive hashes disagree")

        artifacts[name] = {
            "source": str(resolved["source"]),
            "hash": record["hash"],
            "policy_hash": record["policy_hash"],
        }

    entries = {entry["instance_id"]: entry for entry in old["entries"]}
    if any(state["instance_id"] not in entries for state in panel):
        raise ValueError("A frozen state refers to an instance outside the original panel")

    probe_hashes = {
        filename: sha(probe / filename)
        for filename in ("manifest.json", "states.json", "cells.jsonl")
    }
    out.mkdir(parents=True, exist_ok=False)
    write(out / "states.json", panel)
    write(
        out / "manifest.json",
        {
            "protocol": "rrce_cross_probe_v2",
            "source_probe": str(probe),
            "source_probe_hashes": probe_hashes,
            "source_run": str(run),
            "source_hashes": current_hashes,
            "source_drift_from_v1": drift,
            "allowed_source_drift": sorted(ALLOWED_SOURCE_DRIFT),
            "script_hash": sha(__file__),
            "v1_script_hash": old["script_hash"],
            "pairs": labels,
            "states": len(panel),
            "instances": sorted({state["instance_id"] for state in panel}),
            "seeds": sorted({state["seed"] for state in panel}),
            "artifacts": artifacts,
            "local_search": {
                "implementation": "ALNSSolver._run_local_search",
                "priced_local_search": True,
                "max_iterations": "instance.task_count",
                "same_as_formal_v3": True,
            },
            "scope": (
                "one-step fixed D/R replay followed by production Priced LS; "
                "diagnostic only, not Full Solve fitness"
            ),
        },
    )

    rows = []
    solvers = {}
    with ExitStack() as stack, (out / "cells.jsonl").open("w", encoding="utf-8") as stream:
        policies = {
            name: stack.enter_context(
                StructuralExecutor(artifacts[name]["source"], expected_hash=artifacts[name]["hash"])
            )
            for name in labels
        }

        for state in panel:
            instance_id = state["instance_id"]
            if instance_id not in solvers:
                inst = instance(entries[instance_id])
                config = ALNSConfig.enhanced(
                    iterations=1,
                    max_runtime_seconds=None,
                    random_seed=state["seed"],
                    priced_local_search=True,
                    local_search_max_iterations=inst.task_count,
                    segment_length=10,
                    destroy_fraction=old["destroy_fraction"],
                    capture_operator_states=False,
                )
                solvers[instance_id] = PopulationPairSolver(
                    inst,
                    constructor=cfg["constructor"],
                    config=config,
                    population_size=int(cfg.get("population_size", 10)),
                    diversity_weight=float(cfg.get("diversity_weight", 0.15)),
                    quality_gap=float(cfg.get("quality_gap", 0.12)),
                    acceptance_mode=cfg.get("population_acceptance", "all"),
                )

            solver = solvers[instance_id]
            parent = MultiRobotSolution(routes=state["routes"])
            parent_eval = solver.solution_evaluator.evaluate(parent)
            if not math.isclose(
                parent_eval.makespan,
                state["makespan"],
                rel_tol=1e-9,
                abs_tol=1e-9,
            ):
                raise ValueError(
                    f"Frozen parent makespan drift: {instance_id}/{state['state_id']}"
                )

            block = probe_state(
                solver,
                parent,
                policies,
                StructuralKernel,
                width=old["beam_width"],
                price_cap=old["price_cap"],
                seed=state["seed"],
            )

            for row in block:
                row.update(
                    instance_id=instance_id,
                    state_id=state["state_id"],
                    origin=state["origin"],
                )
                if row["valid"]:
                    repaired = MultiRobotSolution(routes=row["after_routes"])
                    pre_eval = solver.solution_evaluator.evaluate(repaired)
                    if not math.isclose(
                        pre_eval.makespan,
                        row["after"],
                        rel_tol=1e-9,
                        abs_tol=1e-9,
                    ):
                        raise ValueError("Repair output differs before LS replay")

                    # Cold-start each diagnostic LS call so LS runtime measurements
                    # are not biased by another pair's warmed incremental-price cache.
                    solver.insertion_pricer.clear_cache()
                    ls_started = perf_counter()
                    refined, refined_eval = solver._run_local_search(repaired)
                    ls_seconds = perf_counter() - ls_started

                    row.update(
                        pre_ls_makespan=pre_eval.makespan,
                        post_ls_makespan=refined_eval.makespan,
                        post_ls_gain=(
                            row["before"] - refined_eval.makespan
                        ) / row["before"],
                        ls_improvement_absolute=pre_eval.makespan - refined_eval.makespan,
                        ls_improvement_fraction=(
                            pre_eval.makespan - refined_eval.makespan
                        ) / pre_eval.makespan,
                        ls_seconds=ls_seconds,
                        post_ls_routes=[list(route) for route in refined.routes],
                        post_ls_costs=list(refined_eval.per_robot_costs),
                    )

                stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                rows.append(row)

            stream.flush()
            print(
                json.dumps(
                    {
                        "stage": "cross_probe_v2",
                        "instance": instance_id,
                        "state": state["state_id"],
                        "valid": sum(row["valid"] for row in block),
                        "total": len(block),
                    }
                ),
                flush=True,
            )

    pre_summary = summarize(rows, labels)
    post_rows = []
    for row in rows:
        if row.get("valid"):
            post_rows.append({**row, "gain": row["post_ls_gain"]})
        else:
            post_rows.append(row)
    post_summary = summarize(post_rows, labels)

    all_valid = bool(rows) and all(row.get("valid") for row in rows)
    by_instance = {}
    if all_valid:
        for row in rows:
            by_instance.setdefault(row["instance_id"], []).append(row)

    mean_ls_fraction = (
        mean(mean(row["ls_improvement_fraction"] for row in values)
             for values in by_instance.values())
        if all_valid else None
    )
    mean_ls_absolute = (
        mean(mean(row["ls_improvement_absolute"] for row in values)
             for values in by_instance.values())
        if all_valid else None
    )
    mean_ls_seconds = (
        mean(mean(row["ls_seconds"] for row in values)
             for values in by_instance.values())
        if all_valid else None
    )

    pre_interaction = pre_summary.get("mean_interaction")
    post_interaction = post_summary.get("mean_interaction")
    interaction_shift = None
    if pre_interaction is not None and post_interaction is not None:
        interaction_shift = [
            [
                post_interaction[i][j] - pre_interaction[i][j]
                for j in range(len(labels))
            ]
            for i in range(len(labels))
        ]

    complete = (
        all_valid
        and pre_summary["complete_states"] == len(panel)
        and post_summary["complete_states"] == len(panel)
    )
    report = {
        "status": "complete" if complete else "incomplete",
        "pre_ls": pre_summary,
        "post_ls": post_summary,
        "mean_ls_improvement_fraction": mean_ls_fraction,
        "mean_ls_improvement_absolute": mean_ls_absolute,
        "mean_ls_seconds": mean_ls_seconds,
        "post_minus_pre_interaction": interaction_shift,
        "scope": "diagnostic one-step compatibility; Full Solve remains official fitness",
    }
    write(out / "summary.json", report)
    print(
        json.dumps(
            {
                "stage": "cross_probe_v2_complete",
                "status": report["status"],
                "states": len(panel),
                "output": str(out),
            }
        ),
        flush=True,
    )
    return 0 if complete else 2


if __name__ == "__main__":
    raise SystemExit(main())
