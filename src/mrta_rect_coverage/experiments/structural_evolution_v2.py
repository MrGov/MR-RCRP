"""V2 offline LLM evolution against generational PopulationPairSolver.

New isolated experiment entry point.  Four generation modes, individual pair
fitness, optional 2-pair portfolio after evolution, and separate reserved checks.
No remote model call is made by --prepare or --preview.
"""
from __future__ import annotations

import argparse
import hashlib
from contextlib import ExitStack
from dataclasses import asdict, replace
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

from ..heuristics.alns_solver import ALNSSolver
from ..heuristics.population_alns import PopulationPairSolver
from ..heuristics.structural_search import (
    MANUAL_PAIRS, StructuralExecutor, StructuralKernel, PairPortfolioSolver, reference_step,
)
from ..core.models import MultiRobotSolution
from ..llm.operator_evolution.candidate_security import validate_candidate_source
from ..llm.operator_evolution.langchain_provider import LangChainOperatorEvolutionProvider
from ..llm.runtime.config import load_from_env
from ..llm.runtime.client_factory import build_langchain_chat_model
from .structural_population import (
    CONTRACT, ROOT, Study, emit, instance, read, save, sha,
)


class UniformPopulationPairSolver(PopulationPairSolver):
    """Use uniform selection, without adaptive weight-based pair probabilities."""

    def _select_operators(self, context):
        pair = self.rng.choice(self.pairs)
        key = self.key(pair)
        self._selected_pair = key
        self._last_selection_action = key
        self.deployment_stats[key]["attempts"] += 1
        return *pair, "uniform"


class EvolutionV2(Study):
    MODES = ("de_novo", "human_guided", "elite_improvement", "complementary")

    def __init__(self, config_path, *, resume=False):
        super().__init__(config_path, resume=resume)
        if self.cfg.get("evaluation_engine") != "population_v2":
            raise ValueError("V2 config must set evaluation_engine='population_v2'")
        self.selection_mode = "adaptive"
        self._validate_config()
        # V2-specific source metadata is recorded in this new, isolated run directory.
        if not resume:
            hashes = read(self.out / "source_hashes.json")
            for path in (Path(__file__), ROOT / "src/mrta_rect_coverage/heuristics/population_alns.py",
                         ROOT / "src/mrta_rect_coverage/heuristics/priced_local_search.py"):
                hashes[str(path.relative_to(ROOT))] = sha(path)
            save(self.out / "source_hashes.json", hashes)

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

    def evaluate(self, label, pairs, role="development", *, selection_mode=None):
        previous = self.selection_mode
        self.selection_mode = (selection_mode if selection_mode is not None
                               else "uniform" if label.endswith("_uniform") else "adaptive")
        try:
            return super().evaluate(label, pairs, role)
        finally:
            self.selection_mode = previous

    def run_one(self, e, seed, pairs, *, reference_executor=False):
        """Population evaluation: full N*seconds_per_task search, setup excluded.

        'pairs=None' is a separate B1 diagnostic; V2's 'manual' baseline uses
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
            conf = self.config(seed, seconds=allowance, iterations=None)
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

    def survivors(self):
        """Only successful LLM pairs are parents: manual/reference are controls."""
        eligible = [a for a in self.archive.values()
                    if a.get("origin") == "llm" and a.get("valid")
                    and a.get("group") in self.groups
                    and self.groups[a["group"]].get("valid")]
        eligible.sort(key=lambda a: (self.groups[a["group"]]["score"], a["id"]))
        if not eligible:
            return []
        chosen = [eligible[0]["id"]]  # overall elite
        for j in range(len(self.entries["development"])):
            winner = min(eligible, key=lambda a:
                self.groups[a["group"]]["relative_by_instance"][j])
            if winner["id"] not in chosen:
                chosen.append(winner["id"])
        chosen.extend(a["id"] for a in eligible if a["id"] not in chosen)
        return chosen[:int(self.cfg["population_capacity"])]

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
        if mode not in self.MODES:
            raise ValueError(f"unknown generation mode: {mode}")
        # Original contract is reused for AST and feature compatibility, but
        # the old statement about one-pass LS and SA is no longer correct.
        contract = CONTRACT.replace(
            "the common one-pass priced LS and SA",
            "the configured priced local search and population survivor selection",
        )
        note = (
            "\nEVALUATION ENVIRONMENT (authoritative): generational PopulationPairSolver, "
            f"P={int(self.cfg['population_size'])}, "
            f"acceptance_mode={self.cfg.get('population_acceptance','all')}; "
            "time-limited N*seconds_per_task search with setup separately recorded. "
            "The candidate is deployed as the ONLY fixed Destroy/Repair pair for "
            "candidate evaluation. Do not design around operator selection roulette. "
            "The host conducts priced local search, typically with a task-count "
            "improvement limit; there is no required online LLM call. "
            "Optimize end-to-end timed makespan, not only one-step repair cost.\n"
        )
        if mode == "de_novo":
            # No inherited source code, reference trace, or action examples.
            mode_note = ("DE NOVO: invent a distinct valid strategy from the mathematical "
                         "features and interface; do not require or imitate reference code.")
        elif mode == "human_guided":
            mode_note = ("HUMAN GUIDED: use the given deterministic reference only as "
                         "technical inspiration; explain what is structurally changed.")
        elif mode == "elite_improvement":
            mode_note = ("ELITE IMPROVEMENT: improve the supplied successful LLM "
                         "parent's behavior using concrete development failures; do "
                         "not merely retune scalar weights.")
        else:
            mode_note = ("COMPLEMENTARY: independently design a different behavior "
                         "addressing the weaknesses of the current top LLM pairs. "
                         "No parent source is provided. It must stand alone as a "
                         "complete Destroy/Repair strategy.")
        prompt = contract + note + "\nMODE: " + mode + "\n" + mode_note + "\n"
        for parent in parents:
            record = self.archive[parent]
            prompt += (f"\nGUIDANCE SOURCE {parent} ({record['origin']}):\n"
                       + (ROOT / record["source"]).read_text(encoding="utf-8") + "\n")
        if mode in {"elite_improvement", "complementary"}:
            summary = []
            for parent_id in self.survivors()[:5]:
                record = self.archive[parent_id]
                group = self.groups[record["group"]]
                summary.append({"id": parent_id, "description": record.get("description"),
                                "score": group["score"],
                                "relative_by_instance": group["relative_by_instance"]})
            prompt += "\nDEVELOPMENT FEEDBACK (no reserved data):\n" + json.dumps(
                summary, ensure_ascii=False, separators=(",", ":")) + "\n"
        if mode == "human_guided":
            behavior = self.out / "behavior" / "reference.json"
            if behavior.is_file():
                trace = read(behavior)
                if trace.get("valid") and trace.get("rows"):
                    prompt += "\nMEASURED REFERENCE SUMMARY:\n" + json.dumps(
                        [{k: row.get(k) for k in ("instance_id", "before", "after", "remove")}
                         for row in trace["rows"][:2]], separators=(",", ":")) + "\n"
        if repair_error:
            old = self.archive[name]
            prompt += ("\nENGINEERING REPAIR: fix actual error " + repair_error
                       + "\nFailed code:\n"
                       + (ROOT / old["source"]).read_text(encoding="utf-8"))
        return prompt

    def request(self, name, round_id, operation, parents, repair_error=None):
        """This is the paid-provider boundary: --prepare/--preview do not enter."""
        if len(self.ledger) >= self.cfg["max_requests"]:
            return None
        # Validate provider setup BEFORE allocating a request directory.
        runtime = replace(load_from_env(), max_retries=0, temperature=None,
                          max_output_tokens=int(self.cfg["max_output_tokens"]))
        if runtime.provider not in {"langchain_openai_compatible", "langchain"}:
            raise ValueError("real provider required")
        folder = self.out / "requests" / f"{len(self.ledger)+1:02d}_{name}"
        folder.mkdir(parents=True, exist_ok=False)
        prompt = self.build_prompt(name, round_id, operation, parents, repair_error)
        prompt_file = folder / "prompt.txt"
        prompt_file.write_text(prompt, encoding="utf-8")
        provider = LangChainOperatorEvolutionProvider(
            build_langchain_chat_model(runtime), raw_response_dir=folder,
            requested_temperature=None)
        log = {"request": len(self.ledger)+1, "candidate": name, "round": round_id,
               "operation": operation, "parents": parents, "repair": bool(repair_error),
               "model": runtime.model, "provider": runtime.provider,
               "prompt_hash": sha(prompt_file), "max_output_tokens": runtime.max_output_tokens,
               "status": "started", "max_retries": 0}
        self.ledger.append(log)
        save(self.out / "requests.json", self.ledger)
        emit(stage="request", candidate=name, operation=operation, number=log["request"])
        started = perf_counter()
        try:
            if operation in {"de_novo", "human_guided"} and not repair_error:
                drafts = provider.generate_operator_candidates(prompt, n=1,
                    operator_type="structural", round_id=round_id)
            else:
                drafts = provider.revise_operator_candidates(prompt, {}, n=1,
                    operator_type="structural", round_id=round_id)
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
        source = folder / "candidate.py"
        source.write_text(draft.code, encoding="utf-8")
        old = self.archive.get(name)
        record = {"id": name, "origin": "llm", "parents": parents,
                  "parent_hashes": [self.archive[x]["hash"] for x in parents],
                  "round": round_id, "operation": operation,
                  "description": draft.description,
                  "source": str(source.relative_to(ROOT)), "hash": sha(source),
                  "pair": [name + ":destroy", name + ":repair"],
                  "request": log["request"], "valid": False,
                  "prior_source": old["source"] if repair_error and old else None}
        save(folder / "lineage.json", record)
        self.archive[name] = record
        self.persist()
        return record

    def candidate(self, name, round_id, operation, parents):
        """Each full candidate is scored with ONE pair, no manual pool added."""
        record = self.archive.get(name)
        if record and record.get("group"):
            return record
        if record is None:
            if any(x["candidate"] == name for x in self.ledger):
                return None  # uncertain previous provider request: no replay
            record = self.request(name, round_id, operation, parents)
        if record is None:
            return None
        max_attempts = 2 if self.cfg.get("allow_engineering_repair", False) else 1
        for attempt in range(max_attempts):
            try:
                validate_candidate_source(
                    (ROOT / record["source"]).read_text(encoding="utf-8"),
                    "structural",
                )
                behavior = self.behavior(name)
                if not behavior.get("valid"):
                    raise ValueError(behavior.get("error", "invalid candidate behavior"))
                record.update(valid=True, fingerprint=behavior["fingerprint"])
                existing = next((x["id"] for x in self.archive.values()
                                 if x["id"] != name and x.get("fingerprint") == behavior["fingerprint"]), None)
                if existing:
                    record.update(valid=False, duplicate_of=existing)
                    self.persist()
                    return record
                data = self.evaluate(name, [record["pair"]])
                record.update(valid=data["valid"], group=name)
                if not data["valid"]:
                    record["error"] = "; ".join(
                        row["error"] or "" for row in data["rows"] if row["error"])
                self.persist()
                return record
            except Exception as exc:
                record["error"] = f"{type(exc).__name__}: {exc}"
                record["valid"] = False
                self.persist()
                if attempt + 1 >= max_attempts:
                    return record
                behavior_file = self.out / "behavior" / f"{name}.json"
                if behavior_file.exists():
                    behavior_file.rename(behavior_file.with_name(name + "_failed.json"))
                record = self.request(name, round_id, operation, parents, repair_error=str(exc))
                if record is None:
                    return None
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

    def _finalize(self, rounds):
        # Composition is downstream of the single-pair search, not the training objective.
        extra = self._compare_pairs()
        labels = ["manual", *[self.archive[x]["group"] for x in self.survivors()], *extra]
        selected = self.best_group(labels)
        singles = [self.archive[x]["group"] for x in self.survivors()]
        best_single = self.best_group(singles) if singles else self.groups["manual"]
        frozen = {"selected": selected, "best_single": best_single,
                  "rounds": rounds, "requests": len(self.ledger),
                  "sources": {name: {"source": a["source"], "hash": a["hash"]}
                              for name, a in self.archive.items()},
                  "reserved_scope": self.cfg.get("reserved_history", "batch-held development examples")}
        freeze_path = self.out / "freeze.json"
        if freeze_path.exists():
            frozen = read(freeze_path)
        else:
            save(freeze_path, frozen)  # freeze BEFORE reserved inputs are read
        for label, group in (("manual", self.groups["manual"]),
                             ("best_single", frozen["best_single"]),
                             ("selected", frozen["selected"])):
            mode = "uniform" if group["label"].endswith("_uniform") else "adaptive"
            self.evaluate(label, group["pairs"], role="reserved", selection_mode=mode)
        self.write_v2_report(frozen)

    def write_v2_report(self, frozen):
        report = {"config": self.cfg, "request_count": len(self.ledger),
                  "frozen": frozen, "development": {}, "reserved": {}}
        for role in ("development", "reserved"):
            baseline_path = self.out / role / "manual.json"
            baseline_rows = read(baseline_path)["rows"]
            ref = {(r["instance_id"], r["seed"]): r for r in baseline_rows}
            for path in sorted((self.out / role).glob("*.json")):
                if (path.name.endswith(".partial.json")
                        or ".failed_" in path.name or ".invalid_" in path.name):
                    continue
                data = read(path)
                if "rows" not in data:
                    continue
                if not data.get("valid"):
                    report[role][data["label"]] = {"valid": False}
                    continue
                rel = []
                for row in data["rows"]:
                    base = ref[(row["instance_id"], row["seed"])]
                    rel.append(100.0 * (base["makespan"] - row["makespan"]) / base["makespan"])
                report[role][data["label"]] = {
                    "valid": True,
                    "mean_improvement_percent": mean(rel),
                    "wins": sum(x > 1e-8 for x in rel),
                    "ties": sum(abs(x) <= 1e-8 for x in rel),
                    "losses": sum(x < -1e-8 for x in rel),
                    "mean_end_to_end_seconds": mean(r["end_to_end_seconds"] for r in data["rows"]),
                    "max_solve_overshoot_seconds": max(
                        (r["overshoot_seconds"] or 0.0) for r in data["rows"]),
                }
        save(self.out / "summary_v2.json", report)
        emit(stage="complete", selected=frozen["selected"]["label"],
             requests=len(self.ledger))

    def run(self):
        start = perf_counter()
        self.seed()
        # Same population engine, same P and same time limit for manual control.
        control_index = int(self.cfg.get("control_manual_pair_index", 1))
        if not 0 <= control_index < len(MANUAL_PAIRS):
            raise ValueError("invalid control_manual_pair_index")
        baseline = self.evaluate("manual", [MANUAL_PAIRS[control_index]])
        if not baseline.get("valid"):
            raise RuntimeError("Manual population baseline failed; stop before any provider requests")
        population = self.survivors()
        best_score = self.best_group(["manual", *[
            self.archive[x]["group"] for x in population]])["score"]
        stalled = 0
        rounds = []
        for round_id in range(1, self.cfg["rounds"] + 1):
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
            scheduled_modes = self._mode_schedule(round_id, population)
            generated = []
            for j, mode in enumerate(scheduled_modes[:self.cfg["children_per_round"]]):
                if len(self.ledger) >= self.cfg["max_requests"]:
                    break
                parents = self._parents_for_mode(mode, population)
                candidate = self.candidate(f"r{round_id}_c{j+1}", round_id, mode, parents)
                if candidate is not None:
                    generated.append(candidate["id"])
            population = self.survivors()
            now = self.best_group(["manual", *[
                self.archive[x]["group"] for x in population]])["score"]
            # A new strategy can count as progress if it offers a concrete
            # per-instance gain without excessive mean regression.
            effective = []
            for name in generated:
                rec = self.archive[name]
                group = self.groups.get(rec.get("group"))
                if not rec.get("valid") or not group or not group["valid"]:
                    continue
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
            elif stalled >= int(self.cfg.get("stagnant_rounds", 2)):
                stop_reason = "stagnation"
            record = {"round": round_id, "modes": scheduled_modes,
                      "generated": generated, "effective": effective,
                      "population": population, "stalled": stalled,
                      "best_score": best_score,
                      "stop": stop_reason is not None,
                      "stop_reason": stop_reason}
            save(round_path, record)
            emit(stage="round_complete", round=round_id, generated=generated,
                 effective=effective, population=population,
                 stop=record["stop"], reason=stop_reason)
            rounds.append(record)
            if stop_reason:
                break
        self._finalize(rounds)
        save(self.out / "invocation_cost.json", {
            "wall_seconds": perf_counter() - start,
            "requests": len(self.ledger),
            "provider_seconds": sum(x.get("seconds", 0.0) for x in self.ledger),
            "development_evaluation_wall_seconds": sum(
                read(path)["wall_seconds"] for path in (self.out / "development").glob("*.json")
                if not path.name.endswith(".partial.json") and "wall_seconds" in read(path)),
            "money_usd": None,
            "note": "Provider billing price is unknown; do not interpret as zero cost",
        })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="configs/structural_evolution_population_v2.json")
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--preview", action="store_true", help="write prompt, no model API call")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--smoke", action="store_true", help="one manual-pair instance, no LLM")
    args = parser.parse_args()
    if sum(bool(x) for x in (args.prepare, args.preview, args.resume, args.report, args.smoke)) != 1:
        parser.error("Choose exactly one of --prepare, --preview, --resume, --report, --smoke")
    study = EvolutionV2(ROOT / args.config, resume=not args.prepare)
    if args.prepare:
        study.seed()
        emit(stage="prepared", output=str(study.out))
    elif args.preview:
        study.seed()
        prompt = study.build_prompt("preview_r1_c1", 1, "de_novo", [])
        path = study.out / "preview_de_novo_prompt.txt"
        path.write_text(prompt, encoding="utf-8")
        emit(stage="preview", path=str(path), chars=len(prompt), api_calls=0)
    elif args.report:
        study.write_v2_report(read(study.out / "freeze.json"))
    elif args.smoke:
        study.seed()
        item = study.entries["development"][0]
        pair = MANUAL_PAIRS[int(study.cfg.get("control_manual_pair_index", 1))]
        result = study.run_one(item, study.cfg["seeds"][0], [pair])
        path = study.out / "smoke_population_manual.json"
        save(path, result)
        emit(stage="smoke", valid=result["valid"], makespan=result.get("makespan"),
             error=result["error"], output=str(path), api_calls=0)
    else:
        study.run()  # calls real model provider after the manual baseline evaluation


if __name__ == "__main__":
    main()
