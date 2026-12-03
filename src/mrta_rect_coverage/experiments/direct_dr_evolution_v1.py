"""Direct D/R operator generation and matched evaluation on the current Debug case.

Stages:
  prepare    - create a frozen experiment record; no model calls
  generate   - request seeded and de-novo complete D/R programs
  smoke      - execute generated operators on the real R2_T20_0 instance
  cross      - 3x3 Manual/LLM D/R cross probe with common Priced LS
  full-solve - Manual, two generated pairs, and mixed portfolio under equal budgets
  report     - assemble a concise report from saved records

This runner does not modify the GitHub repository or the frozen Score Policy
implementation. It adds one direct-operator experiment path.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import random
from time import perf_counter

from ..core.instance_loader import load_instance
from ..core.incremental_route import RouteIncrementalEvaluator
from ..core.models import MultiRobotSolution
from ..heuristics.alns_solver import ALNSConfig
from ..heuristics.population_alns import PopulationPairSolver
from ..heuristics.priced_local_search import run_priced_local_search
from ..llm.operator_evolution.candidate_execution import CandidateProxy
from ..llm.operator_evolution.candidate_security import (
    code_sha256,
    validate_candidate_source,
)
from ..llm.operator_evolution.persistent_candidate_execution import PersistentCandidateProxy
from ..llm.operator_evolution.direct_protocols import DirectRepairContext
from ..llm.operator_evolution.provider_factory import build_provider
from ..llm.prompts.direct_dr import (
    MANUAL_DESTROY_SEED,
    MANUAL_REPAIR_SEED,
    build_direct_destroy_prompt,
    build_direct_repair_prompt,
)


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT = ROOT / "outputs" / "direct_dr_evolution_v1"
MANUAL_DESTROY = "bottleneck_route_destroy"
MANUAL_REPAIR = "regret_k_insertion"
GENERATED_NAMES = {
    "destroy_seeded": "llm_destroy_seeded",
    "destroy_novel": "llm_destroy_novel",
    "repair_seeded": "llm_repair_seeded",
    "repair_novel": "llm_repair_novel",
}


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def output_path(value: str | None) -> Path:
    return Path(value).resolve() if value else DEFAULT_OUTPUT


def load_config(out: Path) -> dict:
    path = out / "experiment_config.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"Experiment is not prepared: {path}. Run --stage prepare first."
        )
    return read_json(path)


def prepare(out: Path) -> None:
    config_path = out / "experiment_config.json"
    config = {
        "experiment": "RRCE Direct D/R Evolution v1",
        "source_branch": "refactor/v3-independent-controller",
        "instance_path": "data/structural_benchmark_v1/development/HV-GEOM/R2_T20_0.txt",
        "instance_id": "R2_T20_0",
        "seed": 23,
        "search_budget_seconds_per_condition": 20.0,
        "population_size": 10,
        "destroy_fraction": 0.2,
        "max_ls_iterations": 20,
        "priced_local_search": True,
        "population_acceptance": "all",
        "diversity_weight": 0.15,
        "quality_gap": 0.12,
        "candidate_timeout_ms": 1500.0,
        "candidate_executor": "PersistentCandidateProxy",
        "generation_plan": {
            "destroy_seeded": "LLM mutation from manual bottleneck destroy",
            "destroy_novel": "LLM de-novo destroy",
            "repair_seeded": "LLM mutation from manual regret repair, conditioned on destroy_seeded",
            "repair_novel": "LLM de-novo repair, conditioned on destroy_novel",
            "provider_requests": 4,
        },
        "comparison_conditions": [
            "manual_only",
            "seeded_generated_pair",
            "denovo_generated_pair",
            "mixed_three_pair_portfolio",
        ],
        "budget_rule": "Generation-Atomic: finish a started generation, then check deadline",
        "scope": "single-instance single-seed Debug; exploratory only",
    }
    if config_path.exists():
        old = read_json(config_path)
        if old != config:
            raise FileExistsError(
                f"{config_path} already exists with different settings; choose a new output directory."
            )
        print(f"Already prepared: {out}")
        return

    instance_path = ROOT / config["instance_path"]
    if not instance_path.is_file():
        raise FileNotFoundError(f"Debug instance not found: {instance_path}")
    inst = load_instance(instance_path)
    if inst.task_count != 20 or inst.robot_count != 2:
        raise ValueError(
            f"Expected R2_T20_0 (2 robots, 20 tasks), got "
            f"{inst.robot_count} robots / {inst.task_count} tasks."
        )

    out.mkdir(parents=True, exist_ok=True)
    for folder in ("seeds", "candidates", "prompts", "raw_responses"):
        (out / folder).mkdir(exist_ok=True)
    (out / "seeds" / "manual_destroy.py").write_text(
        MANUAL_DESTROY_SEED.strip() + "\n", encoding="utf-8"
    )
    (out / "seeds" / "manual_repair.py").write_text(
        MANUAL_REPAIR_SEED.strip() + "\n", encoding="utf-8"
    )
    config["instance_sha256"] = sha256_file(instance_path)
    config["manual_destroy_seed_sha256"] = sha256_file(out / "seeds" / "manual_destroy.py")
    config["manual_repair_seed_sha256"] = sha256_file(out / "seeds" / "manual_repair.py")
    write_json(config_path, config)
    print(f"Prepared Direct D/R v1: {out}")


def _provider(out: Path):
    return build_provider(
        "langchain_openai_compatible",
        raw_response_dir=out / "raw_responses",
    )


def _save_draft(out: Path, name: str, kind: str, draft, prompt: str,
                metadata: dict, origin: str, parent: str | None):
    source = draft.code
    path = out / "candidates" / f"{name}.py"
    path.write_text(source.rstrip() + "\n", encoding="utf-8")
    record = {
        "name": name,
        "operator_type": kind,
        "path": str(path.relative_to(ROOT)),
        "sha256": code_sha256(source),
        "file_sha256": sha256_file(path),
        "description": draft.description,
        "llm_name": draft.name,
        "origin": origin,
        "parent": parent,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "provider_metadata": metadata,
    }
    manifest_path = out / "candidates.json"
    records = read_json(manifest_path) if manifest_path.exists() else {}
    records[name] = record
    write_json(manifest_path, records)
    return record



def _parse_direct_raw_response(raw_path: Path, operator_type: str, round_id: int):
    'Parse Direct D/R raw responses, including [name, description, code].'
    from ..llm.operator_evolution.schemas import GeneratedOperatorDraft

    raw_text = raw_path.read_text(encoding="utf-8").strip()
    parsed = json.loads(raw_text)

    name = None
    description = None
    source = None

    if (
        isinstance(parsed, list)
        and len(parsed) == 3
        and all(isinstance(item, str) for item in parsed)
    ):
        name, description, source = parsed
    elif isinstance(parsed, dict) and isinstance(parsed.get("code"), str):
        name = parsed.get("name", f"{operator_type}_candidate")
        description = parsed.get("description", "Direct D/R candidate")
        source = parsed["code"]
    elif (
        isinstance(parsed, list)
        and parsed
        and isinstance(parsed[0], dict)
        and isinstance(parsed[0].get("code"), str)
    ):
        item = parsed[0]
        name = item.get("name", f"{operator_type}_candidate")
        description = item.get("description", "Direct D/R candidate")
        source = item["code"]
    else:
        raise ValueError("Raw response is JSON but has an unsupported Direct D/R schema")

    source = source.strip()
    validate_candidate_source(source, operator_type)
    return [
        GeneratedOperatorDraft(
            operator_id=f"{operator_type}_direct_r{round_id:03d}",
            operator_type=operator_type,
            round_id=round_id,
            name=name or f"{operator_type}_candidate",
            description=description or "Direct D/R candidate",
            source="langchain_raw_response",
            code=source,
            module_filename=f"{operator_type}_direct_r{round_id:03d}.py",
        )
    ]


def _generate_direct_candidates(provider, prompt: str, operator_type: str,
                                round_id: int, out: Path):
    'Reuse a parseable saved response before spending another LLM request.'
    raw_path = (
        out / "raw_responses"
        / f"generate_{operator_type}_round_{round_id:03d}_raw.txt"
    )
    if raw_path.is_file():
        try:
            drafts = _parse_direct_raw_response(raw_path, operator_type, round_id)
            print(f"Recovered {operator_type} candidate from saved raw response.")
            return drafts
        except (ValueError, json.JSONDecodeError, SyntaxError):
            pass

    drafts = provider.generate_operator_candidates(
        prompt, 1, operator_type, round_id
    )
    if drafts:
        return drafts

    if raw_path.is_file():
        return _parse_direct_raw_response(raw_path, operator_type, round_id)
    return []


def generate(out: Path) -> None:
    load_config(out)
    manifest_path = out / "candidates.json"
    records = read_json(manifest_path) if manifest_path.exists() else {}
    provider = _provider(out)

    jobs = [
        (
            "destroy_seeded", "destroy", 0, "seeded",
            build_direct_destroy_prompt(
                round_id=0, seed_source=MANUAL_DESTROY_SEED, mode="seeded", n=1
            ),
            None,
        ),
        (
            "destroy_novel", "destroy", 1, "de_novo",
            build_direct_destroy_prompt(
                round_id=1, seed_source=None, mode="de_novo", n=1
            ),
            None,
        ),
    ]
    for name, kind, round_id, mode, prompt, parent in jobs:
        if name in records:
            continue
        (out / "prompts" / f"{name}.txt").write_text(prompt, encoding="utf-8")
        drafts = _generate_direct_candidates(provider, prompt, kind, round_id, out)
        if not drafts:
            raise RuntimeError(
                f"No parsed candidate for {name}; inspect raw_responses and prompt."
            )
        _save_draft(
            out, name, kind, drafts[0], prompt,
            dict(provider.last_call_metadata), mode, parent,
        )
        records = read_json(manifest_path)

    destroy_seeded = (ROOT / records["destroy_seeded"]["path"]).read_text(encoding="utf-8")
    destroy_novel = (ROOT / records["destroy_novel"]["path"]).read_text(encoding="utf-8")
    repair_jobs = [
        (
            "repair_seeded", 2, "seeded", MANUAL_REPAIR_SEED,
            destroy_seeded, "destroy_seeded",
        ),
        (
            "repair_novel", 3, "de_novo", None,
            destroy_novel, "destroy_novel",
        ),
    ]
    for name, round_id, mode, seed_source, destroy_source, parent in repair_jobs:
        if name in records:
            continue
        prompt = build_direct_repair_prompt(
            round_id=round_id,
            seed_source=seed_source,
            destroy_source=destroy_source,
            mode=mode,
            n=1,
        )
        (out / "prompts" / f"{name}.txt").write_text(prompt, encoding="utf-8")
        drafts = _generate_direct_candidates(provider, prompt, "repair", round_id, out)
        if not drafts:
            raise RuntimeError(
                f"No parsed candidate for {name}; inspect raw_responses and prompt."
            )
        _save_draft(
            out, name, "repair", drafts[0], prompt,
            dict(provider.last_call_metadata), mode, parent,
        )
        records = read_json(manifest_path)

    write_json(out / "generation_summary.json", {
        "requests_planned": 4,
        "requests_recorded": len(records),
        "candidate_names": list(records),
        "llm_calls": 4,
        "note": "Generation only; no candidate has been declared executable until --stage smoke.",
    })
    print(f"Generated and saved {len(records)} direct D/R candidates.")


class DirectDROperatorSolver(PopulationPairSolver):
    """Population solver using full D/R functions and exact Repair pricing."""

    def _wrap_external_destroy(self, external_fn, operator_name: str):
        def wrapped(solution, evaluation, remove_count):
            from ..llm.operator_evolution.protocols import DestroyContext

            context = DestroyContext(
                instance=self.instance,
                per_robot_costs=list(evaluation.per_robot_costs),
                route_costs_makespan=evaluation.makespan,
                remove_count=remove_count,
            )
            candidate_rng = random.Random(self.rng.getrandbits(64))
            outcome = self._execute_external(
                external_fn,
                (
                    MultiRobotSolution(routes=[list(route) for route in solution.routes]),
                    context,
                    candidate_rng,
                ),
            )
            if outcome.status != "success":
                self._record_execution_fallback("destroy", operator_name, outcome)
                return self._random_destroy(solution, evaluation, remove_count)

            self.generated_route_dp_calls += outcome.route_dp_calls
            self.generated_route_dp_cache_misses += outcome.route_dp_cache_misses
            try:
                partial = outcome.result.partial_solution
                removed = list(outcome.result.removed_tasks)
            except Exception as exc:
                self._record_fallback(
                    "destroy", operator_name, "contract_validation",
                    f"invalid destroy result: {type(exc).__name__}: {exc}",
                    execution_status="invalid_result", outcome=outcome,
                )
                return self._random_destroy(solution, evaluation, remove_count)

            if (
                len(removed) != min(remove_count, self.instance.task_count)
                or not self._is_valid_destroy_partition(solution, partial, removed)
            ):
                self._record_fallback(
                    "destroy", operator_name, "contract_validation",
                    "destroy returned an inconsistent task partition",
                    execution_status="invalid_solution", outcome=outcome,
                )
                return self._random_destroy(solution, evaluation, remove_count)
            return partial, removed

        return wrapped

    def _wrap_external_repair(self, external_fn, operator_name: str):
        def wrapped(partial_solution, removed_tasks, partial_eval):
            bottleneck = 0
            if partial_eval.per_robot_costs:
                bottleneck = max(
                    range(len(partial_eval.per_robot_costs)),
                    key=partial_eval.per_robot_costs.__getitem__,
                )
            pricing = RouteIncrementalEvaluator(
                self.cost_matrix,
                self.states_by_task,
                cache_limit=64,
            )
            context = DirectRepairContext(
                instance=self.instance,
                per_robot_costs=list(partial_eval.per_robot_costs),
                route_costs_makespan=partial_eval.makespan,
                bottleneck_route_id=int(bottleneck),
                insertion_pricer=pricing,
            )
            candidate_rng = random.Random(self.rng.getrandbits(64))
            outcome = self._execute_external(
                external_fn,
                (
                    MultiRobotSolution(routes=[list(route) for route in partial_solution.routes]),
                    list(removed_tasks),
                    context,
                    candidate_rng,
                ),
            )
            if outcome.status != "success":
                self._record_execution_fallback("repair", operator_name, outcome)
                return self._greedy_insertion(partial_solution, removed_tasks, partial_eval)

            self.generated_route_dp_calls += outcome.route_dp_calls
            self.generated_route_dp_cache_misses += outcome.route_dp_cache_misses
            try:
                repaired = outcome.result.solution
            except Exception as exc:
                self._record_fallback(
                    "repair", operator_name, "contract_validation",
                    f"invalid repair result: {type(exc).__name__}: {exc}",
                    execution_status="invalid_result", outcome=outcome,
                )
                return self._greedy_insertion(partial_solution, removed_tasks, partial_eval)

            if not self._is_valid_full_solution(repaired):
                self._record_fallback(
                    "repair", operator_name, "contract_validation",
                    "repair returned an invalid or incomplete solution",
                    execution_status="invalid_solution", outcome=outcome,
                )
                return self._greedy_insertion(partial_solution, removed_tasks, partial_eval)
            return repaired

        return wrapped


def _candidate_proxies(out: Path, timeout_ms: float):
    records = read_json(out / "candidates.json")
    proxies = {}
    for key, record in records.items():
        path = ROOT / record["path"]
        source = path.read_text(encoding="utf-8")
        if code_sha256(source) != record["sha256"]:
            raise ValueError(f"Candidate source changed after generation: {key}")
        validate_candidate_source(source, record["operator_type"])
        cold = CandidateProxy(
            path=path,
            operator_type=record["operator_type"],
            expected_code_hash=record["sha256"],
            timeout_ms=timeout_ms,
        )
        proxies[key] = PersistentCandidateProxy.from_validated(cold)
    return proxies


def _register_candidates(solver: DirectDROperatorSolver, proxies: dict):
    names = {}
    for key, proxy in proxies.items():
        operator_name = GENERATED_NAMES[key]
        if key.startswith("destroy_"):
            solver.register_development_destroy(proxy, name=operator_name)
        else:
            solver.register_development_repair(proxy, name=operator_name)
        names[key] = operator_name
    return names


def _new_solver(config: dict, *, seed: int | None = None):
    inst = load_instance(ROOT / config["instance_path"])
    solver_config = ALNSConfig(
        iterations=0,
        random_seed=config["seed"] if seed is None else seed,
        priced_local_search=True,
        destroy_fraction=config["destroy_fraction"],
    )
    return DirectDROperatorSolver(
        inst,
        constructor="spatial_sort",
        config=solver_config,
        population_size=config["population_size"],
        diversity_weight=config["diversity_weight"],
        quality_gap=config["quality_gap"],
        acceptance_mode=config["population_acceptance"],
    )


def smoke(out: Path) -> None:
    config = load_config(out)
    proxies = _candidate_proxies(out, config["candidate_timeout_ms"])
    try:
        solver = _new_solver(config)
        names = _register_candidates(solver, proxies)
        initial = MultiRobotSolution(
            routes=[list(route) for route in solver.initial_solution.routes]
        )
        initial_eval = solver.solution_evaluator.evaluate(initial)
        remove_count = max(1, int(config["destroy_fraction"] * solver.instance.task_count))
        pairs = [
            ("manual_destroy_seeded_repair", MANUAL_DESTROY, names["repair_seeded"]),
            ("manual_destroy_novel_repair", MANUAL_DESTROY, names["repair_novel"]),
            ("seeded_destroy_manual_repair", names["destroy_seeded"], MANUAL_REPAIR),
            ("novel_destroy_manual_repair", names["destroy_novel"], MANUAL_REPAIR),
            ("seeded_matched_pair", names["destroy_seeded"], names["repair_seeded"]),
            ("novel_matched_pair", names["destroy_novel"], names["repair_novel"]),
        ]
        rows = []
        for label, destroy_name, repair_name in pairs:
            solver.rng = random.Random(config["seed"])
            solver.insertion_pricer.clear_cache()
            fallback_start = len(solver.fallback_events)
            started = perf_counter()
            partial, removed = solver.destroy_ops[destroy_name](
                initial, initial_eval, remove_count
            )
            partial_eval = solver.solution_evaluator.evaluate_partial(partial)
            repaired = solver.repair_ops[repair_name](partial, removed, partial_eval)
            final_eval = solver.solution_evaluator.evaluate(repaired)
            fallback_events = solver.fallback_events[fallback_start:]
            rows.append({
                "label": label,
                "destroy": destroy_name,
                "repair": repair_name,
                "removed_tasks": removed,
                "partial_routes": partial.routes,
                "repaired_routes": repaired.routes,
                "makespan_before": initial_eval.makespan,
                "makespan_after_repair": final_eval.makespan,
                "elapsed_seconds": perf_counter() - started,
                "fallback_events": fallback_events,
                "valid": solver._is_valid_full_solution(repaired) and not fallback_events,
            })
        write_json(out / "smoke.json", {
            "instance": config["instance_id"],
            "seed": config["seed"],
            "rows": rows,
            "all_passed": all(row["valid"] for row in rows),
        })
        print(f"Smoke complete: {sum(row['valid'] for row in rows)}/{len(rows)} pair calls valid.")
        if not all(row["valid"] for row in rows):
            raise RuntimeError("One or more direct D/R smoke calls failed; inspect smoke.json.")
    finally:
        for proxy in proxies.values():
            proxy.close()


def cross_probe(out: Path) -> None:
    config = load_config(out)
    proxies = _candidate_proxies(out, config["candidate_timeout_ms"])
    try:
        solver = _new_solver(config)
        names = _register_candidates(solver, proxies)
        parent = MultiRobotSolution(
            routes=[list(route) for route in solver.initial_solution.routes]
        )
        parent_eval = solver.solution_evaluator.evaluate(parent)
        destroyers = {
            "manual": MANUAL_DESTROY,
            "seeded": names["destroy_seeded"],
            "novel": names["destroy_novel"],
        }
        repairs = {
            "manual": MANUAL_REPAIR,
            "seeded": names["repair_seeded"],
            "novel": names["repair_novel"],
        }
        remove_count = max(1, int(config["destroy_fraction"] * solver.instance.task_count))
        rows = []
        for d_label, d_name in destroyers.items():
            for r_label, r_name in repairs.items():
                solver.rng = random.Random(config["seed"])
                solver.insertion_pricer.clear_cache()
                fallback_start = len(solver.fallback_events)
                started = perf_counter()

                t0 = perf_counter()
                partial, removed = solver.destroy_ops[d_name](
                    MultiRobotSolution(routes=[list(route) for route in parent.routes]),
                    parent_eval,
                    remove_count,
                )
                destroy_seconds = perf_counter() - t0

                partial_eval = solver.solution_evaluator.evaluate_partial(partial)
                t0 = perf_counter()
                repaired = solver.repair_ops[r_name](partial, removed, partial_eval)
                repair_seconds = perf_counter() - t0
                repaired_eval = solver.solution_evaluator.evaluate(repaired)

                t0 = perf_counter()
                improved, improved_eval = run_priced_local_search(
                    repaired,
                    solver.solution_evaluator,
                    solver.insertion_pricer,
                    max_iterations=config["max_ls_iterations"],
                )
                ls_seconds = perf_counter() - t0
                fallback_events = solver.fallback_events[fallback_start:]
                rows.append({
                    "destroy_label": d_label,
                    "repair_label": r_label,
                    "destroy": d_name,
                    "repair": r_name,
                    "removed_tasks": removed,
                    "makespan_before": parent_eval.makespan,
                    "makespan_pre_ls": repaired_eval.makespan,
                    "makespan_post_ls": improved_eval.makespan,
                    "destroy_seconds": destroy_seconds,
                    "repair_seconds": repair_seconds,
                    "ls_seconds": ls_seconds,
                    "total_seconds": perf_counter() - started,
                    "pre_ls_improvement": parent_eval.makespan - repaired_eval.makespan,
                    "post_ls_improvement": parent_eval.makespan - improved_eval.makespan,
                    "routes_pre_ls": repaired.routes,
                    "routes_post_ls": improved.routes,
                    "fallback_events": fallback_events,
                    "valid": solver._is_valid_full_solution(improved) and not fallback_events,
                })
        write_json(out / "cross_probe.json", {
            "instance": config["instance_id"],
            "seed": config["seed"],
            "parent_routes": parent.routes,
            "parent_makespan": parent_eval.makespan,
            "remove_count": remove_count,
            "ls_max_iterations": config["max_ls_iterations"],
            "rows": rows,
        })
        print(f"Cross Probe complete: {sum(row['valid'] for row in rows)}/{len(rows)} combinations valid.")
    finally:
        for proxy in proxies.values():
            proxy.close()


def full_solve(out: Path) -> None:
    config = load_config(out)
    proxies = _candidate_proxies(out, config["candidate_timeout_ms"])
    try:
        manual_pair = (MANUAL_DESTROY, MANUAL_REPAIR)
        seeded_pair = (GENERATED_NAMES["destroy_seeded"], GENERATED_NAMES["repair_seeded"])
        novel_pair = (GENERATED_NAMES["destroy_novel"], GENERATED_NAMES["repair_novel"])
        conditions = [
            ("manual_only", [manual_pair]),
            ("seeded_generated_pair", [seeded_pair]),
            ("denovo_generated_pair", [novel_pair]),
            ("mixed_three_pair_portfolio", [manual_pair, seeded_pair, novel_pair]),
        ]
        rows = []
        for label, pairs in conditions:
            solver_config = ALNSConfig.enhanced(
                iterations=None,
                max_runtime_seconds=config["search_budget_seconds_per_condition"],
                random_seed=config["seed"],
                priced_local_search=config["priced_local_search"],
                segment_length=10,
                destroy_fraction=config["destroy_fraction"],
            )
            solver = DirectDROperatorSolver(
                load_instance(ROOT / config["instance_path"]),
                constructor="spatial_sort",
                config=solver_config,
                population_size=config["population_size"],
                diversity_weight=config["diversity_weight"],
                quality_gap=config["quality_gap"],
                acceptance_mode=config["population_acceptance"],
            )
            _register_candidates(solver, proxies)
            solver.set_pairs(pairs)
            started = perf_counter()
            result = solver.solve()
            verified = solver.solution_evaluator.evaluate(result.best_solution)
            elapsed = perf_counter() - started
            rows.append({
                "condition": label,
                "pairs": [list(pair) for pair in pairs],
                "makespan": verified.makespan,
                "per_robot_costs": verified.per_robot_costs,
                "initial_makespan": result.initial_makespan,
                "iterations_completed": result.iterations_completed,
                "generations_completed": result.generations_completed,
                "generations_attempted": result.generations_attempted,
                "incomplete_iterations": result.incomplete_iterations,
                "runtime_seconds": result.runtime_seconds,
                "end_to_end_seconds": elapsed,
                "budget_seconds": config["search_budget_seconds_per_condition"],
                "budget_overrun_seconds": max(
                    0.0, result.runtime_seconds - config["search_budget_seconds_per_condition"]
                ),
                "population_initialization_seconds": result.population_initialization_seconds,
                "timing_breakdown_seconds": result.timing_breakdown_seconds,
                "generated_operator_execution": result.generated_operator_execution,
                "pair_stats": getattr(solver, "deployment_stats", {}),
                "population_history": result.population_history,
                "fallback_count": len(result.fallback_events),
                "fallback_events": result.fallback_events,
                "independent_solution_recheck": True,
                "valid": solver._is_valid_full_solution(result.best_solution),
            })
        write_json(out / "full_solve.json", {
            "instance": config["instance_id"],
            "seed": config["seed"],
            "budget_per_condition_seconds": config["search_budget_seconds_per_condition"],
            "conditions": rows,
        })
        print("Full Solve complete:")
        for row in rows:
            print(
                f"  {row['condition']}: makespan={row['makespan']:.3f}, "
                f"children={row['iterations_completed']}, "
                f"runtime={row['runtime_seconds']:.3f}s"
            )
    finally:
        for proxy in proxies.values():
            proxy.close()


def report(out: Path) -> None:
    config = load_config(out)
    lines = [
        "# RRCE Direct D/R Evolution v1 — Debug Report",
        "",
        f"- Instance: `{config['instance_id']}`",
        f"- Seed: `{config['seed']}`",
        f"- Budget: `{config['search_budget_seconds_per_condition']}` seconds per Full Solve condition",
        "- Scope: single-instance, single-seed exploratory Debug",
        "",
    ]
    cross_path = out / "cross_probe.json"
    if cross_path.exists():
        cross = read_json(cross_path)
        lines += [
            "## Cross Probe",
            "",
            "| Destroy | Repair | Pre-LS | Post-LS | D (s) | R (s) | LS (s) | Valid |",
            "|---|---|---:|---:|---:|---:|---:|---|",
        ]
        for row in cross["rows"]:
            lines.append(
                f"| {row['destroy_label']} | {row['repair_label']} | "
                f"{row['makespan_pre_ls']:.3f} | {row['makespan_post_ls']:.3f} | "
                f"{row['destroy_seconds']:.4f} | {row['repair_seconds']:.4f} | "
                f"{row['ls_seconds']:.4f} | {row['valid']} |"
            )
        lines.append("")
    full_path = out / "full_solve.json"
    if full_path.exists():
        full = read_json(full_path)
        lines += [
            "## Full Solve",
            "",
            "| Condition | Makespan | Children | Generations | Runtime (s) | Overrun (s) | Valid |",
            "|---|---:|---:|---:|---:|---:|---|",
        ]
        for row in full["conditions"]:
            lines.append(
                f"| {row['condition']} | {row['makespan']:.3f} | "
                f"{row['iterations_completed']} | {row['generations_completed']} | "
                f"{row['runtime_seconds']:.3f} | {row['budget_overrun_seconds']:.3f} | "
                f"{row['valid']} |"
            )
        lines.append("")
    lines += [
        "## Interpretation",
        "",
        "This is a one-instance, one-seed Debug run. It is not evidence of general superiority. "
        "Cross Probe isolates D/R behavior on a common parent; Full Solve measures the complete "
        "Population LNS system under equal nominal budgets. Candidate fallback events must be "
        "reported separately and must not be attributed as generated-operator success.",
        "",
    ]
    (out / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"Report written: {out / 'REPORT.md'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stage",
        required=True,
        choices=("prepare", "generate", "smoke", "cross", "full-solve", "report"),
    )
    parser.add_argument("--output", default=None, help="Optional output directory")
    args = parser.parse_args()
    out = Path(args.output).resolve() if args.output else DEFAULT_OUTPUT
    actions = {
        "prepare": prepare,
        "generate": generate,
        "smoke": smoke,
        "cross": cross_probe,
        "full-solve": full_solve,
        "report": report,
    }
    actions[args.stage](out)


if __name__ == "__main__":
    main()
