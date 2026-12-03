"""V3 LLM program evolution with instance-block racing and crash-safe solve cache.

No LLM is called by --prepare / --preview / --smoke / --race-selftest / --report.
"""
from __future__ import annotations

import argparse
import ast
from contextlib import ExitStack
from dataclasses import asdict, replace
import hashlib
import inspect
import json
from pathlib import Path
import random
from statistics import mean
from time import perf_counter

from ..core.instance_loader import load_instance
from ..core.models import MultiRobotSolution
from ..heuristics.alns_solver import ALNSConfig, ALNSSolver
from ..heuristics.population_alns import PopulationPairSolver
from ..heuristics.structural_search import (
    MANUAL_PAIRS, PairPortfolioSolver, StructuralExecutor, StructuralKernel,
    reference_step,
)
from ..llm.operator_evolution.structural_policy import assemble_score_source, validate_score_source
from ..llm.operator_evolution.langchain_provider import LangChainOperatorEvolutionProvider
from ..llm.runtime.config import load_from_env
from ..llm.runtime.client_factory import build_langchain_chat_model
from .racing import BlockCache, atomic_json, stable_hash, statistical_prune, stratified_order


ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "data/structural_benchmark_v1"

# Static local-import closure for the V3 experiment and its Population-ALNS,
# structural execution, evaluation, and provider call paths. Package initializers
# are included because Python executes them while importing submodules. Historical
# exports reached only through those initializers are intentionally not treated
# as algorithm dependencies. Candidate source bytes and dataset inputs have their
# own existing hash records.
SOURCE_FILES = tuple(sorted({
    "src/mrta_rect_coverage/__init__.py",
    "src/mrta_rect_coverage/core/__init__.py",
    "src/mrta_rect_coverage/core/cost_matrix.py",
    "src/mrta_rect_coverage/core/dp_evaluator.py",
    "src/mrta_rect_coverage/core/enums.py",
    "src/mrta_rect_coverage/core/incremental_route.py",
    "src/mrta_rect_coverage/core/instance_loader.py",
    "src/mrta_rect_coverage/core/models.py",
    "src/mrta_rect_coverage/core/solution_evaluator.py",
    "src/mrta_rect_coverage/core/state_generator.py",
    "src/mrta_rect_coverage/experiments/__init__.py",
    "src/mrta_rect_coverage/experiments/racing.py",
    "src/mrta_rect_coverage/experiments/structural_evolution_v3.py",
    "src/mrta_rect_coverage/heuristics/__init__.py",
    "src/mrta_rect_coverage/heuristics/alns_solver.py",
    "src/mrta_rect_coverage/heuristics/baseline_solver.py",
    "src/mrta_rect_coverage/heuristics/constructors.py",
    "src/mrta_rect_coverage/heuristics/decision_audit.py",
    "src/mrta_rect_coverage/heuristics/local_search.py",
    "src/mrta_rect_coverage/heuristics/neighborhood.py",
    "src/mrta_rect_coverage/heuristics/population_alns.py",
    "src/mrta_rect_coverage/heuristics/priced_local_search.py",
    "src/mrta_rect_coverage/heuristics/search_budget.py",
    "src/mrta_rect_coverage/heuristics/structural_search.py",
    "src/mrta_rect_coverage/llm/__init__.py",
    "src/mrta_rect_coverage/llm/advisor_interface.py",
    "src/mrta_rect_coverage/llm/operator_evolution/__init__.py",
    "src/mrta_rect_coverage/llm/operator_evolution/candidate_execution.py",
    "src/mrta_rect_coverage/llm/operator_evolution/candidate_security.py",
    "src/mrta_rect_coverage/llm/operator_evolution/eligibility_policy.py",
    "src/mrta_rect_coverage/llm/operator_evolution/langchain_provider.py",
    "src/mrta_rect_coverage/llm/operator_evolution/persistent_candidate_execution.py",
    "src/mrta_rect_coverage/llm/operator_evolution/protocols.py",
    "src/mrta_rect_coverage/llm/operator_evolution/provider_interface.py",
    "src/mrta_rect_coverage/llm/operator_evolution/schemas.py",
    "src/mrta_rect_coverage/llm/operator_evolution/structural_policy.py",
    "src/mrta_rect_coverage/llm/operator_evolution/utils.py",
    "src/mrta_rect_coverage/llm/runtime/__init__.py",
    "src/mrta_rect_coverage/llm/runtime/client_factory.py",
    "src/mrta_rect_coverage/llm/runtime/config.py",
    "src/mrta_rect_coverage/utils/__init__.py",
    "src/mrta_rect_coverage/utils/geometry.py",
}))


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verify_source_hashes(source_files, recorded_hashes):
    expected = set(source_files)
    recorded = set(recorded_hashes)
    if recorded != expected:
        missing = sorted(expected - recorded)
        added = sorted(recorded - expected)
        raise RuntimeError(
            "Source file set changed after --prepare "
            f"(missing records: {missing}; unexpected records: {added}). "
            "Use a new output_dir and run --prepare again."
        )
    for relative_path in sorted(expected):
        path = ROOT / relative_path
        if not path.is_file() or sha(path) != recorded_hashes[relative_path]:
            raise RuntimeError(
                f"Source drift after --prepare: {relative_path}. "
                "Use a new output_dir and run --prepare again."
            )


def emit(**values):
    print(json.dumps(values, ensure_ascii=True), flush=True)


def instance(entry):
    if entry["split"] != "development":
        raise ValueError("development inputs only")
    if "input_path" in entry:
        path = (ROOT / entry["input_path"]).resolve()
        allowed = (ROOT / "outputs/structural_population/deploy_check_003/inputs").resolve()
        if not path.is_relative_to(allowed):
            raise ValueError("custom input escaped frozen check inputs")
    else:
        path = DATA / entry["path"]
    if sha(path) != entry["sha256"]:
        raise ValueError("instance hash mismatch")
    return load_instance(path)




class UniformPopulationPairSolver(PopulationPairSolver):
    """PopulationPairSolver using uniform rather than adaptive pair selection."""

    def _select_operators(self, context):
        pair = self.rng.choice(self.pairs)
        key = self.key(pair)
        self._selected_pair = key
        self._last_selection_action = key
        self.deployment_stats[key]["attempts"] += 1
        return *pair, "uniform"


class EvolutionV3:
    MODES = ("de_novo", "human_guided", "elite_improvement", "complementary")

    """Four LLM generation modes + *program-level* statistical racing."""

    def __init__(self, config_path: str | Path, *, resume: bool = False,
                 retry_failed: bool = False):
        config_path = Path(config_path)
        supplied = read(config_path)
        if supplied.get("evaluation_engine") != "population_racing_v3":
            raise ValueError("V3 JSON requires evaluation_engine='population_racing_v3'")
        self.cfg = supplied
        if not (1 <= self.cfg["rounds"] <= 4
                and 1 <= self.cfg["children_per_round"] <= 4
                and self.cfg["max_requests"] <= 32):
            raise ValueError("outside authorized limits")
        self.out = ROOT / self.cfg["output_dir"]
        if resume:
            if read(self.out / "config.json") != self.cfg:
                raise ValueError("resume config mismatch")
        else:
            self.out.mkdir(parents=True, exist_ok=False)
            save(self.out / "config.json", self.cfg)
            entries = read(DATA / "manifest.json")["entries"]
            lookup = {entry["instance_id"]: entry for entry in entries}
            chosen = {
                role: [lookup[instance_id] for instance_id in self.cfg[role]]
                for role in ("development", "reserved")
            }
            if any(entry["split"] != "development"
                   for values in chosen.values() for entry in values):
                raise ValueError("invalid split")
            if set(self.cfg["development"]) & set(self.cfg["reserved"]):
                raise ValueError("overlapping holdout")
            save(self.out / "entries.json", chosen)
            save(self.out / "source_hashes.json", {})
        self.entries = read(self.out / "entries.json")
        self.archive = read(self.out / "archive.json") if (self.out / "archive.json").exists() else {}
        self.ledger = read(self.out / "requests.json") if (self.out / "requests.json").exists() else []
        self.groups = read(self.out / "groups.json") if (self.out / "groups.json").exists() else {}
        self.rng = random.Random(1102)
        self.selection_mode = "adaptive"
        self._validate_config()
        self._validate_racing_config()
        self.retry_failed = retry_failed

        lock = self.out / "source_hashes.json"
        hashes = read(lock)
        if not resume:
            hashes = {relative_path: sha(ROOT / relative_path)
                      for relative_path in SOURCE_FILES}
            atomic_json(lock, hashes)
        else:
            verify_source_hashes(SOURCE_FILES, hashes)

        self._hash_lock = read(lock)
        # Include all evaluated algorithm source files in cache identity.
        self._protocol_digest = stable_hash({
            "config": self.cfg, "source_hashes": self._hash_lock,
        })
        self.block_cache = BlockCache(
            self.out / "racing", self._protocol_digest, retry_failed=retry_failed,
        )
        self.block_order = stratified_order(self.entries["development"],
                                            int(self.cfg.get("racing", {}).get("order_seed", 1102)))
        order_path = self.out / "racing" / "evaluation_blocks.json"
        expected = {
            "protocol_digest": self._protocol_digest,
            "instance_order": [x["instance_id"] for x in self.block_order],
            "seeds": list(self.cfg["seeds"]),
            "unit": "one instance, averaged across all declared seeds",
        }
        if order_path.exists():
            if read(order_path) != expected:
                raise RuntimeError("Existing Racing block order differs from frozen protocol")
        else:
            atomic_json(order_path, expected)

    def _validate_config(self):
        c = self.cfg
        if not 1 <= int(c.get("population_size", 10)) <= 100:
            raise ValueError("population_size must be between 1 and 100")
        if c.get("population_acceptance", "all") not in {"all", "sa"}:
            raise ValueError("population_acceptance must be 'all' or 'sa'")
        if not (0 <= float(c.get("diversity_weight", .15)) <= 1):
            raise ValueError("invalid diversity_weight")
        if not (0 <= float(c.get("quality_gap", .12)) < 1):
            raise ValueError("invalid quality_gap")
        if float(c.get("seconds_per_task", 1.0)) <= 0:
            raise ValueError("seconds_per_task must be positive")

    def config(self, seed, seconds=None, iterations=None, local_search_max_iterations=None):
        return ALNSConfig.enhanced(iterations=iterations, max_runtime_seconds=seconds,
            random_seed=seed, priced_local_search=True, segment_length=10,
            destroy_fraction=.2, capture_operator_states=False,
            local_search_max_iterations=local_search_max_iterations)

    def seed(self):
        if self.archive:
            return
        folder = self.out / "sources"
        folder.mkdir()
        for index, pair in enumerate(MANUAL_PAIRS):
            name = f"manual_{index}"
            source = "\n".join(inspect.getsource(getattr(ALNSSolver, "_" + method))
                                 for method in pair)
            path = folder / f"{name}.py"
            path.write_text(source, encoding="utf-8")
            self.archive[name] = {
                "id": name, "origin": "manual", "parents": [],
                "source": str(path.relative_to(ROOT)), "hash": sha(path),
                "pair": list(pair), "valid": True, "operation": "seed",
            }
        path = folder / "reference.py"
        path.write_text(inspect.getsource(reference_step).replace(
            "def reference_step(", "def search_step("), encoding="utf-8")
        self.archive["reference"] = {
            "id": "reference", "origin": "deterministic", "parents": [],
            "source": str(path.relative_to(ROOT)), "hash": sha(path),
            "pair": ["reference:destroy", "reference:repair"], "valid": True,
            "operation": "seed",
        }
        self.persist()

    def attach(self, solver, pairs, stack, record=False, reference_executor=False):
        kernels = {}
        executors = {}
        ids = sorted({name.split(":")[0] for pair in pairs for name in pair if ":" in name})
        for name in ids:
            record_data = self.archive[name]
            if sha(ROOT / record_data["source"]) != record_data["hash"]:
                raise ValueError("source drift")
            if name == "reference" and not reference_executor:
                policy = reference_step
            else:
                policy = stack.enter_context(StructuralExecutor(
                    ROOT / record_data["source"], expected_hash=record_data["hash"]))
                executors[name] = policy
            kernel = StructuralKernel(solver, policy, width=self.cfg["beam_width"],
                price_cap=self.cfg["price_cap"], record_features=record)
            solver.add_kernel(name, kernel)
            kernels[name] = kernel
        solver.set_pairs(pairs)
        return kernels, executors

    def best_group(self, labels=None):
        values = [group for key, group in self.groups.items()
                  if group["valid"] and (labels is None or key in labels)]
        best = min(group["score"] for group in values)
        close = [group for group in values if group["score"] <= best + .0005]
        return min(close, key=lambda group: (
            len({name.split(":")[0] for pair in (group["pairs"] or [])
                 for name in pair if ":" in name}),
            len(group["pairs"] or MANUAL_PAIRS), group["score"], group["label"]))

    def run_one(self, e, seed, pairs, *, reference_executor=False):
        """Population evaluation: full N*seconds_per_task search, setup excluded.

        'pairs=None' is a separate B1 diagnostic; the manual baseline uses
        exactly ONE fixed manual pair under the same PopulationPairSolver.
        """
        t0 = perf_counter()
        allowance = float(self.cfg["seconds_per_task"]) * int(e["n_tasks"])
        solver = None
        result = None
        error = None
        setup = None
        kernels = {}
        executors = {}
        try:
            inst = instance(e)
            conf = self.config(
                seed,
                seconds=allowance,
                iterations=None,
                local_search_max_iterations=inst.task_count if pairs is not None else None,
            )
            if pairs is None:
                solver = ALNSSolver(inst, constructor=self.cfg["constructor"], config=conf)
            else:
                solver_type = (UniformPopulationPairSolver if self.selection_mode == "uniform"
                               else PopulationPairSolver)
                solver = solver_type(
                    inst, constructor=self.cfg["constructor"], config=conf,
                    population_size=int(self.cfg.get("population_size", 10)),
                    diversity_weight=float(self.cfg.get("diversity_weight", .15)),
                    quality_gap=float(self.cfg.get("quality_gap", .12)),
                    acceptance_mode=self.cfg.get("population_acceptance", "all"),
                )
            with ExitStack() as stack:
                if pairs is not None:
                    kernels, executors = self.attach(solver, pairs, stack,
                        reference_executor=reference_executor)
                setup = perf_counter() - t0
                # Population initialization takes place inside solve(); its time
                # is separately recorded and not subtracted from ALNS search budget.
                assert solver.config.iterations is None
                assert solver.config.max_runtime_seconds == allowance
                result = solver.solve()
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        elapsed = perf_counter() - t0
        solve_seconds = result.runtime_seconds if result is not None else None
        row = {
            "instance_id": e["instance_id"], "seed": seed,
            "budget_seconds": allowance, "budget_scope": "search_only",
            "setup_seconds": setup if setup is not None else elapsed,
            "end_to_end_seconds": elapsed,
            "overshoot_seconds": max(0.0, solve_seconds - allowance) if solve_seconds is not None else None,
            "non_search_seconds": max(0.0, elapsed - solve_seconds) if solve_seconds is not None else elapsed,
            "error": error, "valid": result is not None,
            "pairs": pairs, "selection_mode": self.selection_mode,
            "config": asdict(solver.config) if solver is not None else None,
            "executors": {name: executor.samples for name, executor in executors.items()},
            "kernel_summary": {name: {
                "calls": len(kernel.records),
                "prices": sum(rec.get("price_requests", rec.get("prices", 0)) for rec in kernel.records),
                "budget_completions": sum(
                    bool(rec.get("status") == "budget_exhausted" or rec.get("budget_stop", False))
                    for rec in kernel.records
                ),
            } for name, kernel in kernels.items()},
        }
        if result is not None:
            row.update({
                "makespan": result.best_evaluation.makespan,
                "routes": result.best_solution.routes,
                "initial": result.initial_makespan,
                "iterations": result.iterations_completed,
                "iterations_attempted": result.iterations_completed + result.incomplete_iterations,
                "incomplete_iterations": result.incomplete_iterations,
                "incomplete_iteration_records": result.incomplete_iteration_records,
                "solve_seconds": result.runtime_seconds,
                "initialization_seconds": result.initialization_seconds,
                "population_initialization_seconds": getattr(result, "population_initialization_seconds", 0),
                "generations_completed": getattr(result, "generations_completed", None),
                "generations_attempted": getattr(result, "generations_attempted", None),
                "population_size_effective": getattr(result, "effective_population_size", None),
                "valid": solver._is_valid_full_solution(result.best_solution),
                "dp": solver.route_dp.statistics(),
                "pricing": solver.insertion_pricer.statistics(),
                "pair_stats": getattr(solver, "deployment_stats", {}),
                "fallbacks": result.fallback_events,
                "structural_work": {
                    "policy_calls": sum(sum(r.get("policy_calls", 0) for r in k.records) for k in kernels.values()),
                    "price_requests": sum(sum(r.get("price_requests", 0) for r in k.records) for k in kernels.values()),
                },
                "history": result.iteration_history,
                "population_history": getattr(result, "population_history", []),
            })
        return row

    def behavior(self, name):
        """Fixed deterministic behavior probe; supports any positive seed count."""
        record = self.archive[name]
        path = self.out / "behavior" / f"{name}.json"
        if path.exists():
            return read(path)
        rows = []
        try:
            manual_rows = read(self.out / "development" / "manual.json")["rows"]
            manual_map = {(x["instance_id"], x["seed"]): x for x in manual_rows}
            with ExitStack() as stack:
                if name == "reference":
                    policy = reference_step
                else:
                    policy = stack.enter_context(StructuralExecutor(
                        ROOT / record["source"], expected_hash=record["hash"]))
                for index, e in enumerate(self.entries["development"][:3]):
                    solver = PairPortfolioSolver(instance(e), config=self.config(71 + index, iterations=1))
                    baseline = manual_map[(e["instance_id"], self.cfg["seeds"][0])]
                    state = (solver.initial_solution if index == 0
                             else MultiRobotSolution(routes=baseline["routes"]))
                    initial = solver.solution_evaluator.evaluate(state)
                    kernel = StructuralKernel(solver, policy,
                        width=int(self.cfg["beam_width"]),
                        price_cap=int(self.cfg["price_cap"]),
                        record_features=(index == 0))
                    partial, removed = kernel.destroy(
                        state, initial, max(2, int(.2 * e["n_tasks"])))
                    repaired = kernel.repair(partial, removed,
                        solver.solution_evaluator.evaluate_partial(partial))
                    final = solver.solution_evaluator.evaluate(repaired)
                    rows.append({"instance_id": e["instance_id"],
                                 "remove": removed, "routes": repaired.routes,
                                 "before": initial.makespan, "after": final.makespan,
                                 "costs": final.per_robot_costs,
                                 "events": kernel.events,
                                 "record": kernel.records[-1] if kernel.records else {}})
            fingerprint = hashlib.sha256(json.dumps(
                [(x["remove"], x["routes"]) for x in rows],
                separators=(",", ":")).encode()).hexdigest()
            data = {"valid": True, "rows": rows, "fingerprint": fingerprint}
        except Exception as exc:
            data = {"valid": False, "rows": rows,
                    "error": f"{type(exc).__name__}: {exc}"}
        save(path, data)
        return data

    def _mode_schedule(self, round_id, population):
        # In round one there is no successful LLM elite to improve.
        if round_id == 1 or not population:
            return ["de_novo", "human_guided", "de_novo", "human_guided"]
        return list(self.MODES)

    def _parents_for_mode(self, mode, population):
        if mode == "human_guided":
            return ["reference"]
        if mode == "elite_improvement" and population:
            return [population[0]]
        # 'de_novo' and 'complementary' have no inherited code.
        return []

    def build_prompt(self, name, round_id, mode, parents, repair_error=None):
        """Ask for two small scoring functions, not a complete search program."""
        modes = {
            "de_novo": "Invent an independent structural scoring strategy.",
            "human_guided": "Use the human reference as inspiration, not as code to copy.",
            "elite_improvement": "Improve the successful parent's decisions using Development feedback.",
            "complementary": "Design scores that address weaknesses of the existing strategies.",
        }
        if mode not in modes:
            raise ValueError(f"unknown generation mode: {mode}")
        contract = '''Design a Destroy-Repair scoring policy for multi-robot rectangular coverage routing.
    Write exactly TWO top-level Python functions (no search_step):
        def score_destroy_candidate(candidate, context):
        def score_repair_option(option, branch_context, global_context):
    Each returns ONE finite int or float. HIGHER score means HIGHER selection priority.
    Use only the fields listed below. No mutation, global state, IO, reflection, solver access,
    annotations, decorators or extra top-level definitions. Optional import math only.
    Use simple bounded arithmetic and conditionals. No task/robot IDs hardcoded.

    DESTROY: the host evaluates each singleton and each offered 2-3 task window that fits the target.
    Candidate dict fields:
      kind: "single" or "window"; tasks: tuple of integer task IDs; size: int
      robot, position: integer robot index and starting route position
      released: exact route cost saved by removing this whole candidate (float, NOT an index)
      makespan, total: exact max and sum of route costs AFTER this candidate is removed
      processing, min_processing: sums of original selected-state and minimum processing times
      incoming: incoming transition cost of the first task
      entry, exit: (x,y) coordinates of the first entry and last exit
    Context dict: costs (tuple of original robot costs), makespan, total,
      remove_count (target number of tasks), remove_limit (hard upper bound).
    Example access: context["costs"][candidate["robot"]] is the original robot cost.
    The host greedily takes highest-score nonoverlapping candidates fitting the remaining target.
    Do not treat joint removal savings as sums of individual savings.

    REPAIR: the host evaluates each EXACT offered insertion across all active branches.
    Option dict fields: task, robot, position, bottleneck (all integer IDs/indices);
      cost, makespan, total (exact resulting destination cost, max cost, sum of costs);
      delta_cost, delta_makespan (result minus current branch values);
      best_makespan, best_total (best option for this task in this branch, lexicographic);
      regret_makespan, regret_total (second-best minus best; total difference can be negative);
      route_length (destination route length before insertion).
    If only one option exists for a task, both regrets are zero.
    Branch context: costs (tuple), makespan, total, remaining_count, branch (integer index).
    Global context: depth, width, prices_remaining, branch_count (all integers).
    The host chooses at most width highest-scoring actions globally, breaks score ties by lower
    makespan then total, and constructs the four-field action dictionaries itself.
    No task insertion or beam management in your function.

    Goal: minimize final makespan of the timed Population-ALNS solve, not just immediate cost.
    Consider load balance, exact joint removal effects, bottleneck migration, insertion regret,
    and reconstruction alternatives. Do not write DP, another solver or local search.
    There is a 150 ms execution limit for the entire batch of score calls in each policy decision.
    Return one complete Markdown Python code block containing both functions and nothing else.
    Use a short docstring per function explaining its decision hypothesis. No prose or placeholders.
    '''
        parts = [contract]
        old = self.archive.get(name) if repair_error else None
        if old is not None:
            parts.append("ENGINEERING REPAIR: correct the reported error. Preserve valid strategy logic.\n"
                         f"ERROR: {repair_error}")
            path = ROOT / old["policy_source"]
            if sha(path) != old["policy_hash"]:
                raise RuntimeError("policy source drift")
            parts.append("FAILED POLICY SOURCE:\n" + path.read_text(encoding="utf-8"))
            return "\n\n".join(parts)

        parts.append(
            f"EVALUATION: Population-ALNS P={self.cfg['population_size']}, "
            f"acceptance={self.cfg.get('population_acceptance', 'all')}, "
            f"search budget=n_tasks*{self.cfg['seconds_per_task']} seconds, "
            f"beam width={self.cfg['beam_width']}, price cap={self.cfg['price_cap']}. "
            "Your pair is evaluated alone; host performs priced local search and population selection."
        )
        parts.append(f"MODE: {mode}\n{modes[mode]}")
        for parent in parents:
            record = self.archive[parent]
            if parent == "reference":
                parts.append("HUMAN REFERENCE: choose the bottleneck robot's best window by released minus "
                             "processing, fill with randomly chosen tasks, then choose tasks by exact "
                             "insertion regret and retain low-makespan reconstruction alternatives. "
                             "Design a different scoring rule within the new interface.")
                path = self.out / "behavior" / "reference.json"
                if path.is_file():
                    trace = read(path)
                    if trace.get("valid"):
                        measured = [{k: row[k] for k in ("instance_id", "before", "after")}
                                    for row in trace["rows"][:2]]
                        parts.append("REFERENCE PROBE (not full solve): " + json.dumps(measured))
            else:
                path = ROOT / record["policy_source"]
                if sha(path) != record["policy_hash"]:
                    raise RuntimeError("parent policy source drift")
                parts.append(f"PARENT POLICY {parent}:\n" + path.read_text(encoding="utf-8"))
        if mode in {"elite_improvement", "complementary"}:
            feedback = []
            for pid in self.survivors()[:5]:
                rec = self.archive[pid]
                group = self.groups[rec["group"]]
                feedback.append({"id": pid, "description": rec.get("description"),
                                 "score": group["score"], "relative_by_instance": dict(zip(
                                     (e["instance_id"] for e in self.entries["development"]),
                                     group["relative_by_instance"]))})
            parts.append("DEVELOPMENT FEEDBACK (lower is better): " + json.dumps(feedback))
        if repair_error:
            parts.append(f"PREVIOUS REPLY FAILED: {repair_error}\nRegenerate both functions in the same mode.")
        return "\n\n".join(parts)

    

    def request(self, name, round_id, operation, parents, repair_error=None):
        """Persist raw score source and assembled executable source separately."""
        if len(self.ledger) >= self.cfg["max_requests"]:
            return None
        runtime = replace(load_from_env(), max_retries=0, temperature=None,
                          max_output_tokens=int(self.cfg["max_output_tokens"]))
        if runtime.provider not in {"langchain_openai_compatible", "langchain"}:
            raise ValueError("real provider required")
        prompt = self.build_prompt(name, round_id, operation, parents, repair_error)
        chat_model = build_langchain_chat_model(runtime)
        folder = self.out / "requests" / f"{len(self.ledger)+1:02d}_{name}"
        folder.mkdir(parents=True, exist_ok=False)
        prompt_file = folder / "prompt.txt"
        prompt_file.write_text(prompt, encoding="utf-8")
        provider = LangChainOperatorEvolutionProvider(
            chat_model, raw_response_dir=folder,
            requested_temperature=None)
        log = {"request": len(self.ledger)+1, "candidate": name, "round": round_id,
               "operation": operation, "parents": parents, "repair": bool(repair_error),
               "model": runtime.model, "provider": runtime.provider,
               "prompt_hash": sha(prompt_file), "max_output_tokens": runtime.max_output_tokens,
               "status": "started", "max_retries": 0}
        self.ledger.append(log)
        save(self.out / "requests.json", self.ledger)
        emit(stage="request", candidate=name, operation=operation, number=log["request"],
             repair=bool(repair_error))
        started = perf_counter()
        try:
            if operation in {"de_novo", "human_guided"} and not repair_error:
                drafts = provider.generate_operator_candidates(prompt, n=1,
                    operator_type="structural_scores", round_id=round_id)
            else:
                drafts = provider.revise_operator_candidates(prompt, {}, n=1,
                    operator_type="structural_scores", round_id=round_id)
            log.update(status="success" if drafts else "parse_failure",
                       metadata=provider.last_call_metadata)
        except Exception as exc:
            drafts = []
            log.update(status="provider_failure", error_type=type(exc).__name__,
                       status_code=getattr(exc, "status_code", None))
        log["seconds"] = perf_counter() - started
        save(self.out / "requests.json", self.ledger)
        if not drafts:
            return None
        draft = drafts[0]
        policy = folder / "policy.py"
        source = folder / "candidate.py"
        policy.write_text(draft.code, encoding="utf-8")
        source.write_text(assemble_score_source(policy.read_text(encoding="utf-8")), encoding="utf-8")
        old = self.archive.get(name)
        record = {"id": name, "origin": "llm", "parents": parents,
                  "parent_hashes": [self.archive[x]["hash"] for x in parents],
                  "round": round_id, "operation": operation, "description": draft.description,
                  "policy_source": str(policy.relative_to(ROOT)), "policy_hash": sha(policy),
                  "source": str(source.relative_to(ROOT)), "hash": sha(source),
                  "pair": [name + ":destroy", name + ":repair"],
                  "request": log["request"], "valid": False,
                  "prior_source": old["source"] if repair_error and old else None}
        save(folder / "lineage.json", record)
        self.archive[name] = record
        self.persist()
        return record

    def _compare_pairs(self):
        """Only after single-pair evolution, test uniform versus adaptive pairing."""
        valid = [self.archive[name] for name in self.survivors()]
        if len(valid) < 2:
            return []
        first = valid[0]
        first_vec = self.groups[first["group"]]["relative_by_instance"]
        others = [a for a in valid if a["id"] != first["id"]]
        other = min(others, key=lambda a: (
            mean(min(x, y) for x, y in zip(
                first_vec, self.groups[a["group"]]["relative_by_instance"])),
            self.groups[a["group"]]["score"], a["id"],
        ))
        selected_pairs = [first["pair"], other["pair"]]
        self.evaluate("pool2_uniform", selected_pairs)
        self.evaluate("pool2_adaptive", selected_pairs)
        return ["pool2_uniform", "pool2_adaptive"]

    def persist(self):
        """Persist linked archive/group indexes atomically for resumability."""
        atomic_json(self.out / "archive.json", self.archive)
        atomic_json(self.out / "groups.json", self.groups)

    def _validate_racing_config(self):
        race = self.cfg.get("racing", {})
        if not isinstance(race, dict):
            raise ValueError("racing must be a JSON object")
        if race.get("mode", "statistical") not in {"debug", "statistical"}:
            raise ValueError("racing.mode must be 'debug' or 'statistical'")
        if not 0.0 < float(race.get("alpha", 0.05)) < 1.0:
            raise ValueError("racing.alpha must be in (0,1)")
        if int(race.get("min_instances", 6)) < 3:
            raise ValueError("racing.min_instances must be >= 3")
        if float(race.get("practical_gap", 0.002)) < 0:
            raise ValueError("racing.practical_gap must be >= 0")
        if int(race.get("min_new_survivors", 1)) < 1:
            raise ValueError("racing.min_new_survivors must be >= 1")
        if int(race.get("test_every_instances", 3)) < 1:
            raise ValueError("racing.test_every_instances must be >= 1")
        if (race.get("enabled", True) and race.get("mode", "statistical") == "statistical"):
            try:
                import scipy.stats  # noqa: F401
            except ImportError as exc:
                raise RuntimeError(
                    "Statistical V3 needs SciPy: conda install scipy"
                ) from exc

    def _pairs_for_label(self, label: str) -> list[list[str]]:
        if label == "manual":
            ix = int(self.cfg.get("control_manual_pair_index", 1))
            return [list(MANUAL_PAIRS[ix])]
        if label in self.archive:
            return [list(self.archive[label]["pair"])]
        raise KeyError(f"No pair definition for candidate {label}")

    def _pair_hashes(self, pairs: list[list[str]] | None) -> dict[str, str]:
        if not pairs:
            return {}
        names = {operator.split(":", 1)[0]
                 for pair in pairs for operator in pair if ":" in operator}
        hashes = {}
        for name in names:
            rec = self.archive.get(name)
            if rec is None:
                raise KeyError(f"Missing generated/reference operator archive: {name}")
            source = ROOT / rec["source"]
            if sha(source) != rec["hash"]:
                raise ValueError(f"Operator source changed after being archived: {name}")
            hashes[name] = rec["hash"]
        return hashes

    def _block(self, label: str, entry: dict, seed: int, pairs: list[list[str]] | None,
               *, role: str, selection_mode: str = "adaptive") -> dict:
        if selection_mode not in {"adaptive", "uniform"}:
            raise ValueError("invalid selection mode")
        previous = self.selection_mode

        def runner():
            self.selection_mode = selection_mode
            try:
                return self.run_one(entry, seed, pairs)
            finally:
                self.selection_mode = previous

        row = self.block_cache.get_or_run(
            role=role, entry=entry, seed=seed, pairs=pairs,
            pair_hashes=self._pair_hashes(pairs), selection_mode=selection_mode,
            runner=runner,
        )
        return row

    def evaluate(self, label, pairs, role="development", *, selection_mode=None):
        """Full group evaluation, assembled from *individual* cached solves.

        Racing calls _block directly during early stages; only FULL candidate
        groups reach this method, and only full groups receive official scores.
        """
        if role not in {"development", "reserved"}:
            raise ValueError("unknown evaluation role")
        pairs = None if pairs is None else [list(pair) for pair in pairs]
        mode = (selection_mode if selection_mode is not None
                else "uniform" if label.endswith("_uniform") else "adaptive")
        path = self.out / role / f"{label}.json"
        if path.exists():
            old = read(path)
            if (old.get("pairs") == pairs and old.get("selection_mode", mode) == mode
                    and old.get("valid")):
                # Recover group index if a crash happened between saving the
                # group JSON and persisting groups.json.
                if role == "development" and label not in self.groups:
                    keys = ("label", "pairs", "valid", "score", "mean_relative",
                            "relative_by_instance")
                    self.groups[label] = {key: old[key] for key in keys}
                    self.persist()
                return old
            # Keep previous invalid/different result, never reuse or overwrite it.
            n = 1
            while path.with_name(f"{label}.previous.{n:03d}.json").exists():
                n += 1
            path.rename(path.with_name(f"{label}.previous.{n:03d}.json"))

        rows = []
        started = perf_counter()
        for entry in self.entries[role]:
            for seed in self.cfg["seeds"]:
                hit_before = self.block_cache.hits
                row = self._block(label, entry, seed, pairs, role=role, selection_mode=mode)
                rows.append(row)
                emit(stage=role, group=label, instance=entry["instance_id"], seed=seed,
                     makespan=row.get("makespan"), cache_reused=self.block_cache.hits > hit_before,
                     seconds=round(row.get("end_to_end_seconds", 0), 3), error=row.get("error"))
                atomic_json(path.with_suffix(".partial.json"), rows)
        data = {
            "label": label, "pairs": pairs, "selection_mode": mode,
            "rows": rows, "wall_seconds": perf_counter() - started,
            "valid": all(row.get("valid") and row.get("error") is None for row in rows),
        }
        if role == "development":
            if label == "manual":
                data.update(score=0.0, mean_relative=0.0,
                            relative_by_instance=[0.0] * len(self.entries[role]))
            elif data["valid"]:
                base_path = self.out / "development" / "manual.json"
                if not base_path.exists():
                    raise RuntimeError("manual baseline must be evaluated first")
                base = {(r["instance_id"], r["seed"]): r for r in read(base_path)["rows"]}
                by = []
                for entry in self.entries["development"]:
                    ds = []
                    for seed in self.cfg["seeds"]:
                        row = next(x for x in rows if x["instance_id"] == entry["instance_id"]
                                   and x["seed"] == seed)
                        manual = base[(entry["instance_id"], seed)]
                        ds.append((row["makespan"] - manual["makespan"]) / manual["makespan"])
                    by.append(mean(ds))
                data.update(mean_relative=mean(by), relative_by_instance=by,
                            score=mean(by) + .1 * max(0.0, max(by)))
            else:
                data.update(score=1e6, mean_relative=1e6, relative_by_instance=[])
            self.groups[label] = {key: data[key] for key in
                                  ("label", "pairs", "valid", "score", "mean_relative", "relative_by_instance")}
        atomic_json(path, data)
        self.persist()
        return data

    def candidate(self, name, round_id, operation, parents):
        """Validate policy source and behavior; at most one extra model request."""
        record = self.archive.get(name)
        if record and record.get("evaluation_status") in {
            "behavior_valid", "racing", "pruned", "fully_evaluated", "failed", "duplicate"
        }:
            return record
        attempts = 2 if self.cfg.get("allow_engineering_repair", False) else 1
        calls = [x for x in self.ledger if x["candidate"] == name]
        if record is None:
            if not calls:
                record = self.request(name, round_id, operation, parents)
                calls = [x for x in self.ledger if x["candidate"] == name]
            if record is None:
                # Only retry a recorded, known parse failure; never replay an uncertain call.
                if attempts == 2 and len(calls) == 1 and calls[0]["status"] == "parse_failure":
                    record = self.request(name, round_id, operation, parents,
                        repair_error="Incomplete or unparseable model response; generate both score functions.")
                if record is None:
                    return None
        startup_retried = False
        while True:
            policy_path = ROOT / record["policy_source"]
            source_path = ROOT / record["source"]
            raw = policy_path.read_text(encoding="utf-8")
            if (sha(policy_path) != record["policy_hash"] or sha(source_path) != record["hash"]
                    or source_path.read_text(encoding="utf-8") != assemble_score_source(raw)):
                raise RuntimeError(f"candidate source drift: {name}")
            try:
                tree = validate_score_source(raw)
                description = " | ".join((ast.get_docstring(node) or "")[:240]
                    for node in tree.body if isinstance(node, ast.FunctionDef)).strip(" |")
                if description:
                    record["description"] = description
                b = self.behavior(name)
                if not b.get("valid"):
                    raise ValueError(b.get("error", "invalid candidate behavior"))
                duplicate = next((x["id"] for x in self.archive.values()
                    if x["id"] != name and x.get("fingerprint") == b["fingerprint"]), None)
                record.pop("error", None)
                if duplicate:
                    record.update(valid=False, evaluation_status="duplicate",
                                  duplicate_of=duplicate, fingerprint=b["fingerprint"])
                else:
                    record.update(valid=True, evaluation_status="behavior_valid",
                                  fingerprint=b["fingerprint"])
                self.persist()
                return record
            except Exception as exc:
                error = str(exc)
                record.update(valid=False, error=f"{type(exc).__name__}: {exc}",
                              evaluation_status="failed")
                self.persist()
                emit(stage="candidate_failed", candidate=name, request=record["request"], error=error)
                startup_timeout = any(msg in error for msg in (
                    "Candidate host import timed out", "Candidate import timed out"))
                used = sum(x["candidate"] == name for x in self.ledger)
                if startup_timeout:
                    if startup_retried:
                        return record
                    startup_retried = True  # Retry the same source, not the LLM.
                elif used >= attempts or len(self.ledger) >= self.cfg["max_requests"]:
                    return record
                old_behavior = self.out / "behavior" / f"{name}.json"
                if old_behavior.exists():
                    idx = 1
                    while old_behavior.with_name(f"{name}_failed_{idx:03d}.json").exists():
                        idx += 1
                    old_behavior.rename(old_behavior.with_name(f"{name}_failed_{idx:03d}.json"))
                if startup_timeout:
                    continue
                revised = self.request(name, round_id, operation, parents, repair_error=error)
                if revised is None:
                    return record  # Preserve failed candidate if the repair reply is unusable.
                record = revised

    def survivors(self):
        """Only candidates with complete, valid Development scores become parents."""
        eligible = [a for a in self.archive.values()
                    if a.get("origin") == "llm" and a.get("valid")
                    and a.get("evaluation_status") == "fully_evaluated"
                    and a.get("group") in self.groups
                    and self.groups[a["group"]].get("valid")
                    and self.groups[a["group"]]["mean_relative"]
                        <= float(self.cfg.get("population_quality_floor", .05))]
        eligible.sort(key=lambda a: (self.groups[a["group"]]["score"], a["id"]))
        if not eligible:
            return []
        selected = [eligible[0]["id"]]
        for i in range(len(self.entries["development"])):
            best = min(eligible, key=lambda a: (
                self.groups[a["group"]]["relative_by_instance"][i], a["id"]))
            if best["id"] not in selected:
                selected.append(best["id"])
        selected.extend(a["id"] for a in eligible if a["id"] not in selected)
        return selected[:int(self.cfg["population_capacity"])]

    def race_round(self, round_id: int, new_ids: list[str], incumbent: str | None):
        """One progressive race across common instances and seeds.

        Pruned programs are NEVER given a whole-development score. A surviving new
        program has visited every Development instance and becomes eligible for it.
        """
        race_config = self.cfg.get("racing", {})
        race_path = self.out / "racing" / f"round_{round_id}_race.json"
        if race_path.exists():
            old = read(race_path)
            if old.get("finished"):
                return old
        active = [name for name in new_ids if self.archive[name].get("valid")
                  and self.archive[name].get("evaluation_status") in {
                      "behavior_valid", "racing", "fully_evaluated"}]
        controls = ["manual"]
        if incumbent and incumbent not in controls:
            controls.append(incumbent)
        for name in active:
            self.archive[name]["evaluation_status"] = "racing"
        self.persist()

        old_state = read(race_path) if race_path.exists() else None
        if old_state is not None:
            if (old_state.get("new_candidates") != new_ids
                    or old_state.get("incumbent") != incumbent):
                raise RuntimeError("Race cohort changed after a partial round; refusing to mix results")
            completed = list(old_state.get("completed_instances", []))
            elimination_log = list(old_state.get("eliminations", []))
            comparisons = list(old_state.get("comparisons", []))
            instance_metrics = dict(old_state.get("instance_metrics", {}))
            active = list(old_state["active"])
            if completed != [x["instance_id"] for x in self.block_order[:len(completed)]]:
                raise RuntimeError("Partial race progress does not match frozen block order")
        else:
            completed = []
            elimination_log = []
            comparisons = []
            instance_metrics = {}
        seeds = list(self.cfg["seeds"])
        manual_pairs = self._pairs_for_label("manual")
        mode = race_config.get("mode", "statistical")
        for entry in self.block_order[len(completed):]:
            # Collect a full seed block for all remaining candidates + controls.
            performance: dict[str, float] = {}
            labels = list(dict.fromkeys([*controls, *active]))
            runs: dict[str, list[dict]] = {}
            for name in labels:
                pair = self._pairs_for_label(name)
                rows = [self._block(name, entry, seed, pair, role="development")
                        for seed in seeds]
                runs[name] = rows
                if any(not row.get("valid") or row.get("error") for row in rows):
                    if name in controls:
                        raise RuntimeError(
                            f"Racing control {name} failed at {entry['instance_id']}; "
                            "repair control before statistical comparison"
                        )
                    active.remove(name)
                    self.archive[name].update(valid=False, evaluation_status="failed",
                                              error=f"Population solve failed on {entry['instance_id']}")
                    elimination_log.append({"candidate": name, "instance": entry["instance_id"],
                                            "reason": "invalid_solve"})
                    self.persist()
            if active:
                for name in [*controls, *active]:
                    relative = []
                    for row, base in zip(runs[name], runs["manual"]):
                        relative.append((row["makespan"] - base["makespan"]) / base["makespan"])
                    performance[name] = mean(relative)
            completed.append(entry["instance_id"])
            instance_metrics[entry["instance_id"]] = performance
            min_n = int(race_config.get("min_instances", 6))
            step = int(race_config.get("test_every_instances", 3))
            looks = [n for n in range(min_n, len(self.block_order) + 1)
                     if (n - min_n) % step == 0 or n == len(self.block_order)]
            if (active and len(completed) in looks
                    and race_config.get("enabled", True) and mode == "statistical"):
                # Cached scalar summaries avoid repeatedly reading large
                # iteration_history arrays during each statistical look.
                instance_curves = {
                    name: [instance_metrics[instance_id][name]
                           for instance_id in completed]
                    for name in performance
                }
                stat = statistical_prune(
                    instance_curves,
                    # Conservative Bonferroni allocation over preplanned looks.
                    # Holm adjustment inside each look covers ALL pairwise tests.
                    alpha=float(race_config.get("alpha", .05)) / max(1, len(looks)),
                    min_instances=int(race_config.get("min_instances", 6)),
                    practical_gap=float(race_config.get("practical_gap", .002)),
                )
                comparisons.append({"after_instance": entry["instance_id"],
                                    "look": len(comparisons) + 1,
                                    "planned_looks": len(looks), **stat})
                may_prune = [name for name in stat["pruned"] if name in active]
                maximum = max(0, len(active) - int(race_config.get("min_new_survivors", 1)))
                # When evidence permits, remove the WORST new candidates first.
                may_prune.sort(key=lambda name: (-mean(instance_curves[name]), name))
                for name in may_prune[:maximum]:
                    active.remove(name)
                    self.archive[name].update(valid=True, evaluation_status="pruned")
                    elimination_log.append({"candidate": name, "instance": entry["instance_id"],
                                            "reason": "statistically_inferior", "stats": stat})
                self.persist()
            atomic_json(race_path, {
                "round": round_id, "finished": False, "new_candidates": new_ids,
                "incumbent": incumbent, "completed_instances": completed,
                "active": active, "eliminations": elimination_log,
                "comparisons": comparisons, "instance_metrics": instance_metrics,
                "block_cache_hits": self.block_cache.hits,
                "block_computations": self.block_cache.computations,
            })
            emit(stage="racing_block", round=round_id, instance=entry["instance_id"],
                 surviving=active, evaluated_instances=len(completed))

        promoted = list(active)
        for name in promoted:
            group = self.evaluate(name, [self.archive[name]["pair"]], role="development")
            if group["valid"]:
                self.archive[name].update(valid=True, evaluation_status="fully_evaluated", group=name)
            else:
                self.archive[name].update(valid=False, evaluation_status="failed",
                                          error="Full Development evaluation failed")
        self.persist()
        output = {
            "round": round_id, "finished": True, "new_candidates": new_ids,
            "incumbent": incumbent, "completed_instances": completed,
            "promoted": [name for name in promoted if self.archive[name]["evaluation_status"] == "fully_evaluated"],
            "eliminations": elimination_log, "comparisons": comparisons,
            "instance_metrics": instance_metrics,
            "block_cache_hits": self.block_cache.hits,
            "block_computations": self.block_cache.computations,
        }
        atomic_json(race_path, output)
        return output

    def _finalize(self, rounds):
        extra = self._compare_pairs()  # uses cached V3 evaluate results
        labels = ["manual", *[self.archive[x]["group"] for x in self.survivors()], *extra]
        selected = self.best_group(labels)
        singles = [self.archive[x]["group"] for x in self.survivors()]
        best_single = self.best_group(singles) if singles else self.groups["manual"]
        frozen = {
            "selected": selected, "best_single": best_single,
            "rounds": rounds, "requests": len(self.ledger),
            "sources": {name: {"source": a["source"], "hash": a["hash"]}
                        for name, a in self.archive.items()},
            "reserved_scope": self.cfg.get("reserved_history", "batch-held development examples"),
            "racing_protocol": self.cfg.get("racing", {}),
        }
        freeze_path = self.out / "freeze.json"
        if freeze_path.exists():
            frozen = read(freeze_path)
        else:
            atomic_json(freeze_path, frozen)
        if not self.cfg.get("racing", {}).get("debug_skip_reserved", False):
            for label, group in (("manual", self.groups["manual"]),
                                 ("best_single", frozen["best_single"]),
                                 ("selected", frozen["selected"])):
                mode = "uniform" if group["label"].endswith("_uniform") else "adaptive"
                self.evaluate(label, group["pairs"], role="reserved", selection_mode=mode)
        self.write_v3_report(frozen)

    def write_v3_report(self, frozen):
        report = {
            "config": self.cfg, "frozen": frozen,
            "requests": len(self.ledger), "development": {}, "reserved": {},
            "racing_rounds": [],
            "evaluation_cache": {"hits": self.block_cache.hits,
                                 "computed": self.block_cache.computations},
        }
        for round_id in range(1, int(self.cfg["rounds"]) + 1):
            path = self.out / "racing" / f"round_{round_id}_race.json"
            if path.exists():
                report["racing_rounds"].append(read(path))
        for role in ("development", "reserved"):
            baseline_path = self.out / role / "manual.json"
            if not baseline_path.exists():
                continue  # debug_skip_reserved is an explicitly incomplete report
            baseline = read(baseline_path)
            if not baseline.get("valid"):
                raise RuntimeError(f"Cannot report with invalid {role} manual baseline")
            base = {(r["instance_id"], r["seed"]): r for r in baseline["rows"]}
            for path in (self.out / role).glob("*.json"):
                if (path.name.endswith(".partial.json") or ".previous." in path.name
                        or ".failed_" in path.name or ".invalid_" in path.name):
                    continue
                data = read(path)
                if not isinstance(data, dict) or "rows" not in data:
                    continue
                if not data.get("valid"):
                    report[role][data["label"]] = {"valid": False}
                    continue
                deltas = [100.0 * (base[(row["instance_id"], row["seed"])]["makespan"]
                                   - row["makespan"])
                          / base[(row["instance_id"], row["seed"])]["makespan"]
                          for row in data["rows"]]
                report[role][data["label"]] = {
                    "valid": True, "mean_improvement_percent": mean(deltas),
                    "wins": sum(d > 1e-8 for d in deltas),
                    "ties": sum(abs(d) <= 1e-8 for d in deltas),
                    "losses": sum(d < -1e-8 for d in deltas),
                    "mean_end_to_end_seconds": mean(row["end_to_end_seconds"] for row in data["rows"]),
                }
        atomic_json(self.out / "summary_v3.json", report)
        emit(stage="complete_v3", selected=frozen["selected"]["label"],
             requests=len(self.ledger),
             reserved_skipped=self.cfg.get("racing", {}).get("debug_skip_reserved", False))

    def run(self):
        started = perf_counter()
        self.seed()
        control_index = int(self.cfg.get("control_manual_pair_index", 1))
        baseline = self.evaluate("manual", [MANUAL_PAIRS[control_index]])
        if not baseline["valid"]:
            raise RuntimeError("Manual baseline invalid; inspect Development/manual.json")
        # Optional reference trace for human-guided prompts, no LLM request.
        if not (self.out / "behavior" / "reference.json").exists():
            b = self.behavior("reference")
            self.archive["reference"].update(valid=b["valid"],
                                              fingerprint=b.get("fingerprint"))
            self.persist()
        population = self.survivors()
        best_score = self.best_group(["manual", *[
            self.archive[name]["group"] for name in population]])["score"]
        stalled = 0
        rounds = []
        for round_id in range(1, int(self.cfg["rounds"]) + 1):
            round_path = self.out / f"round_{round_id}.json"
            if round_path.exists():
                previous = read(round_path)
                rounds.append(previous)
                population = previous["population"]
                best_score = previous["best_score"]
                stalled = previous["stalled"]
                if previous["stop"]:
                    break
                continue

            previous_elite = population[0] if population else None
            modes = self._mode_schedule(round_id, population)
            new_ids = []
            for index, mode in enumerate(modes[:int(self.cfg["children_per_round"])]):
                name = f"r{round_id}_c{index+1}"
                if len(self.ledger) >= self.cfg["max_requests"] and name not in self.archive:
                    continue
                parents = self._parents_for_mode(mode, population)
                record = self.candidate(name, round_id, mode, parents)
                if record is not None:
                    new_ids.append(record["id"])
            # A crash after any provider call is recoverable through archive/ledger.
            atomic_json(self.out / f"round_{round_id}_generated.json",
                        {"round": round_id, "generated": new_ids, "modes": modes})
            race = self.race_round(round_id, new_ids, previous_elite)
            population = self.survivors()
            now = self.best_group(["manual", *[
                self.archive[name]["group"] for name in population]])["score"]
            effective = []
            for name in race["promoted"]:
                rec = self.archive[name]
                group = self.groups[rec["group"]]
                if (group["mean_relative"] <= float(self.cfg.get("population_quality_floor", .05))
                        and min(group["relative_by_instance"]) < -.0005):
                    effective.append(name)
            progress = now < best_score - .0005 or bool(effective)
            stalled = 0 if progress else stalled + 1
            best_score = min(best_score, now)
            stop_reason = None
            if round_id == self.cfg["rounds"]:
                stop_reason = "round_budget"
            elif len(self.ledger) >= self.cfg["max_requests"]:
                stop_reason = "request_budget"
            elif stalled >= self.cfg.get("stagnant_rounds", 2):
                stop_reason = "stagnation"
            record = {"round": round_id, "modes": modes, "generated": new_ids,
                      "promoted": race["promoted"], "effective": effective,
                      "population": population, "stalled": stalled,
                      "best_score": best_score, "stop": stop_reason is not None,
                      "stop_reason": stop_reason}
            atomic_json(round_path, record)
            emit(stage="round_complete", round=round_id, generated=new_ids,
                 promoted=race["promoted"], effective=effective, stop=record["stop"])
            rounds.append(record)
            if stop_reason:
                break
        self._finalize(rounds)
        atomic_json(self.out / "invocation_cost.json", {
            "session_wall_seconds": perf_counter() - started,
            "requests": len(self.ledger),
            "provider_seconds": sum(x.get("seconds", 0.0) for x in self.ledger),
            "block_cache_hits_this_session": self.block_cache.hits,
            "block_solves_this_session": self.block_cache.computations,
            "money_usd": None,
            "note": "Provider price unavailable; runtime and tokens are logged without fabricating cost",
        })


def selftest_racing() -> None:
    """Synthetic no-API/no-ALNS test for deterministic ordering, cache, and stats."""
    from tempfile import TemporaryDirectory
    entries = [{"instance_id": f"demo/T{20+i*10}_0", "n_tasks": 20+i*10,
                "sha256": f"sha{i}"} for i in range(8)]
    assert sorted(x["instance_id"] for x in stratified_order(entries)) == sorted(
        x["instance_id"] for x in entries)
    with TemporaryDirectory() as temp:
        cache = BlockCache(Path(temp), "synthetic-protocol")
        calls = []
        def execute():
            calls.append(1)
            return {"instance_id": entries[0]["instance_id"], "seed": 23,
                    "makespan": 100.0, "valid": True, "error": None}
        opts = dict(role="development", entry=entries[0], seed=23,
                    pairs=[["demo:destroy", "demo:repair"]], pair_hashes={"demo": "abc"},
                    selection_mode="adaptive", runner=execute)
        assert cache.get_or_run(**opts)["makespan"] == 100
        assert cache.get_or_run(**opts)["makespan"] == 100
        assert len(calls) == 1 and cache.hits == 1
        print("Racing cache self-test: PASS; no model API or ALNS call")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="configs/structural_evolution_population_v3.json")
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("prepare", "preview", "smoke", "resume", "report", "race-selftest"):
        modes.add_argument("--" + mode, action="store_true")
    parser.add_argument("--retry-failed", action="store_true",
                        help="explicitly retry previously failed blocks, keeping old records")
    args = parser.parse_args()
    if args.race_selftest:
        selftest_racing()
        return
    study = EvolutionV3(ROOT / args.config, resume=not args.prepare,
                        retry_failed=args.retry_failed)
    if args.prepare:
        study.seed()
        emit(stage="prepared_v3", output=str(study.out), llm_calls=0)
    elif args.preview:
        study.seed()
        prompt = study.build_prompt("preview_r1_c1", 1, "de_novo", [])
        path = study.out / "preview_de_novo_prompt.txt"
        path.write_text(prompt, encoding="utf-8")
        emit(stage="preview", path=str(path), chars=len(prompt), llm_calls=0)
    elif args.smoke:
        study.seed()
        entry = study.entries["development"][0]
        pair = MANUAL_PAIRS[int(study.cfg.get("control_manual_pair_index", 1))]
        result = study.run_one(entry, study.cfg["seeds"][0], [pair])
        save(study.out / "smoke_population_manual.json", result)
        emit(stage="smoke", valid=result["valid"], makespan=result.get("makespan"),
             error=result["error"], llm_calls=0)
    elif args.report:
        study.write_v3_report(read(study.out / "freeze.json"))
    else:
        study.run()  # can make paid LLM requests


if __name__ == "__main__":
    main()
