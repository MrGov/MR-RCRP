"""Block-level persistent cache and conservative statistical racing for MR-RCRP.

One comparison block is an *instance* with all configured seeds, not one seed.
All candidate solves use the unmodified PopulationPairSolver search budget.
No LLM API is imported or called from this module.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import shutil
from pathlib import Path
from statistics import mean, median
from typing import Any, Callable, Sequence


def stable_hash(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False, indent=2, allow_nan=False)
        file.flush()
        os.fsync(file.fileno())
    os.replace(tmp, path)


def stratified_order(entries: Sequence[dict], seed: int = 1102) -> list[dict]:
    """Choose contrasting task sizes early; order is independent of solver outcomes."""
    groups: dict[int, list[dict]] = {}
    for entry in entries:
        groups.setdefault(int(entry["n_tasks"]), []).append(entry)
    rng = random.Random(seed)
    for group in groups.values():
        group.sort(key=lambda x: x["instance_id"])
        rng.shuffle(group)
    result = []
    while any(groups.values()):
        for n in sorted(groups):
            if groups[n]:
                result.append(groups[n].pop())
    return result


class BlockCache:
    """Cache one complete invocation (operator pair, instance, seed, solver config).

    Valid results and failures are both persisted: a process restart never blindly
    repeats an expensive solve. retry_failed=True keeps the old failure in retries/.
    """

    def __init__(self, root: Path, protocol_digest: str, *, retry_failed: bool = False):
        self.root = Path(root)
        self.protocol_digest = protocol_digest
        self.retry_failed = retry_failed
        self.hits = 0
        self.computations = 0

    def get_or_run(
        self,
        *,
        role: str,
        entry: dict,
        seed: int,
        pairs: list[list[str]] | None,
        pair_hashes: dict[str, str],
        selection_mode: str,
        runner: Callable[[], dict],
    ) -> dict:
        signature = {
            "version": "racing-block-v3",
            "protocol_digest": self.protocol_digest,
            "role": role,
            "instance_id": entry["instance_id"],
            "instance_sha256": entry["sha256"],
            "seed": int(seed),
            "pairs": pairs,
            "pair_hashes": pair_hashes,
            "selection_mode": selection_mode,
        }
        key = stable_hash(signature)
        path = self.root / "results" / role / f"{key}.json"
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("signature") != signature:
                raise ValueError(f"cache collision / stale metadata: {path}")
            old = payload["row"]
            if old.get("valid") and old.get("error") is None:
                self.hits += 1
                return old
            if not self.retry_failed:
                self.hits += 1
                return old
            retry_dir = self.root / "retries" / role
            retry_dir.mkdir(parents=True, exist_ok=True)
            count = 1
            while (retry_dir / f"{key}.failed.{count:03d}.json").exists():
                count += 1
            shutil.move(str(path), str(retry_dir / f"{key}.failed.{count:03d}.json"))
        self.computations += 1
        try:
            row = runner()
        except Exception as exc:
            row = {"instance_id": entry["instance_id"], "seed": int(seed),
                   "valid": False, "error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(row, dict):
            raise TypeError("block runner must return a dictionary")
        if row.get("instance_id") != entry["instance_id"] or row.get("seed") != int(seed):
            raise ValueError("block runner returned mismatched instance or seed")
        atomic_json(path, {"signature": signature, "row": row})
        return row


def holm_adjust(p_values: list[tuple[tuple[str, str], float]]) -> dict[tuple[str, str], float]:
    """Holm step-down adjustment for the complete set of pairwise comparisons."""
    ordered = sorted(p_values, key=lambda x: x[1])
    m = len(ordered)
    adjusted: dict[tuple[str, str], float] = {}
    running = 0.0
    for index, (key, p) in enumerate(ordered):
        running = max(running, min(1.0, (m - index) * p))
        adjusted[key] = running
    return adjusted


def statistical_prune(
    relative_by_instance: dict[str, list[float]],
    *,
    alpha: float,
    min_instances: int,
    practical_gap: float,
) -> dict[str, Any]:
    """Friedman omnibus then two-sided Wilcoxon/Holm all-pairs comparisons.

    Candidates share the same independent *instances*, each aggregated over seeds.
    All pairwise tests (rather than only a selected winner) are corrected, so the
    identity of the best candidate is not used to choose the correction family.
    Nonetheless selection and repeated interim testing are exploratory, and should
    NOT be reported as a confirmatory family-wise guarantee.
    """
    labels = sorted(relative_by_instance)
    if not labels:
        return {"pruned": [], "reason": "no_candidates"}
    n = len(relative_by_instance[labels[0]])
    if any(len(relative_by_instance[label]) != n for label in labels):
        raise ValueError("candidates do not share the same instance blocks")
    if n < min_instances or len(labels) < 2:
        return {"pruned": [], "reason": "insufficient_instances_or_candidates",
                "instances": n, "candidates": labels}
    try:
        from scipy.stats import friedmanchisquare, wilcoxon
    except ImportError as exc:
        raise RuntimeError(
            "Statistical racing requires scipy (conda install scipy or pip install scipy>=1.11)."
        ) from exc

    winner = min(labels, key=lambda label: (mean(relative_by_instance[label]), label))
    overall_p = None
    if len(labels) >= 3:
        result = friedmanchisquare(*(relative_by_instance[label] for label in labels))
        overall_p = float(result.pvalue)
        if not math.isfinite(overall_p) or overall_p >= alpha:
            return {"pruned": [], "reason": "friedman_not_significant",
                    "instances": n, "best": winner, "friedman_p": overall_p}

    raw: list[tuple[tuple[str, str], float]] = []
    for i, left in enumerate(labels):
        for right in labels[i + 1:]:
            differences = [a - b for a, b in zip(
                relative_by_instance[left], relative_by_instance[right]
            )]
            if all(abs(d) < 1e-14 for d in differences):
                p = 1.0
            else:
                p = float(wilcoxon(differences, alternative="two-sided",
                                   zero_method="wilcox", method="auto").pvalue)
                if not math.isfinite(p):
                    p = 1.0
            raw.append(((left, right), p))
    adjusted = holm_adjust(raw)
    inferior = []
    for label in labels:
        if label == winner:
            continue
        key = tuple(sorted((label, winner)))
        differences = [a - b for a, b in zip(
            relative_by_instance[label], relative_by_instance[winner]
        )]
        if (adjusted[key] < alpha and median(differences) > practical_gap
                and mean(differences) > practical_gap):
            inferior.append(label)
    return {"pruned": inferior, "reason": "statistical_evidence",
            "instances": n, "best": winner, "friedman_p": overall_p,
            "pairwise_holm_p": {f"{a}__vs__{b}": p for (a, b), p in adjusted.items()},
            "alpha": alpha, "practical_gap": practical_gap,
            "note": "Exploratory repeated-look tests; validate selected programs on unused instances."}
