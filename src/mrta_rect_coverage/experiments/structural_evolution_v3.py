"""V3 LLM program evolution with instance-block racing and crash-safe solve cache.

V3 inherits the verified V2 LLM provider, candidate contract, behavior probe,
PopulationPairSolver run_one, and portfolio deployment. No LLM is called by
--prepare / --preview / --smoke / --race-selftest / --report.
"""
from __future__ import annotations

import argparse
from pathlib import Path
from statistics import mean
from time import perf_counter

from ..heuristics.structural_search import MANUAL_PAIRS
from ..llm.operator_evolution.candidate_security import validate_candidate_source
from .racing import BlockCache, atomic_json, stable_hash, statistical_prune, stratified_order
from .structural_evolution_v2 import EvolutionV2
from .structural_population import ROOT, Study, emit, read, save, sha


class EvolutionV3(EvolutionV2):
    """Four LLM generation modes + *program-level* statistical racing."""

    def __init__(self, config_path: str | Path, *, resume: bool = False,
                 retry_failed: bool = False):
        config_path = Path(config_path)
        supplied = read(config_path)
        if supplied.get("evaluation_engine") != "population_racing_v3":
            raise ValueError("V3 JSON requires evaluation_engine='population_racing_v3'")
        # Call Study directly: EvolutionV2.__init__ deliberately requires V2.
        Study.__init__(self, config_path, resume=resume)
        self.selection_mode = "adaptive"
        self._validate_config()  # Inherited V2 population configuration checks.
        self._validate_racing_config()
        self.retry_failed = retry_failed

        source_files = [
            Path(__file__),
            Path(__file__).with_name("racing.py"),
            Path(__file__).with_name("structural_evolution_v2.py"),
            ROOT / "src/mrta_rect_coverage/heuristics/population_alns.py",
            ROOT / "src/mrta_rect_coverage/heuristics/priced_local_search.py",
        ]
        lock = self.out / "source_hashes.json"
        hashes = read(lock)
        if not resume:
            for path in source_files:
                hashes[str(path.relative_to(ROOT))] = sha(path)
            atomic_json(lock, hashes)
        else:
            # Reject stale caching after ANY recorded algorithm source drift,
            # including the base Study and StructuralKernel modules.
            for key, recorded_sha in hashes.items():
                path = ROOT / key
                if not path.is_file() or sha(path) != recorded_sha:
                    raise RuntimeError(
                        f"Source drift after --prepare: {key}. "
                        "Use a new output_dir for changed algorithm code."
                    )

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
        """Generate/validate candidate ONLY; never run full Development here."""
        record = self.archive.get(name)
        if record and record.get("evaluation_status") in {
            "behavior_valid", "racing", "pruned", "fully_evaluated", "failed", "duplicate"
        }:
            return record
        if record is None:
            if any(x["candidate"] == name for x in self.ledger):
                return None  # uncertain API call: never replay automatically
            record = self.request(name, round_id, operation, parents)
        if record is None:
            return None
        max_attempts = 2 if self.cfg.get("allow_engineering_repair", False) else 1
        for attempt in range(max_attempts):
            try:
                validate_candidate_source(
                    (ROOT / record["source"]).read_text(encoding="utf-8"), "structural")
                b = self.behavior(name)
                if not b.get("valid"):
                    raise ValueError(b.get("error", "invalid candidate behavior"))
                duplicate = next((x["id"] for x in self.archive.values()
                                  if x["id"] != name and x.get("fingerprint") == b["fingerprint"]), None)
                if duplicate:
                    record.update(valid=False, evaluation_status="duplicate",
                                  duplicate_of=duplicate, fingerprint=b["fingerprint"])
                else:
                    record.update(valid=True, evaluation_status="behavior_valid",
                                  fingerprint=b["fingerprint"])
                self.persist()
                return record
            except Exception as exc:
                record.update(valid=False, error=f"{type(exc).__name__}: {exc}",
                              evaluation_status="failed")
                self.persist()
                if attempt + 1 >= max_attempts:
                    return record
                old_behavior = self.out / "behavior" / f"{name}.json"
                if old_behavior.exists():
                    idx = 1
                    while old_behavior.with_name(f"{name}_failed_{idx:03d}.json").exists():
                        idx += 1
                    old_behavior.rename(old_behavior.with_name(f"{name}_failed_{idx:03d}.json"))
                record = self.request(name, round_id, operation, parents, repair_error=str(exc))
                if record is None:
                    return None
        return record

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
        extra = self._compare_pairs()  # inherited V2 implementation; uses cached V3 evaluate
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
                if len(self.ledger) >= self.cfg["max_requests"]:
                    break
                parents = self._parents_for_mode(mode, population)
                record = self.candidate(f"r{round_id}_c{index+1}", round_id, mode, parents)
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
