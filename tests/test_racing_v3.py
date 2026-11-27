"""Pure Racing tests; do not import LLM provider or call an ALNS solver."""
from pathlib import Path

import pytest

from mrta_rect_coverage.experiments.racing import (
    BlockCache,
    holm_adjust,
    stable_hash,
    statistical_prune,
    stratified_order,
)


def test_stratified_order_is_deterministic_and_interleaves_scales():
    data = [
        {"instance_id": f"dev/T{n}_{rep}", "n_tasks": n}
        for n in (20, 40, 60) for rep in range(4)
    ]
    order = stratified_order(data, seed=9)
    assert len(order) == len(data)
    assert len({x["instance_id"] for x in order}) == len(data)
    assert [x["n_tasks"] for x in order[:3]] == [20, 40, 60]
    assert stratified_order(data, seed=9) == order


def test_block_cache_reuses_and_retries_failed_results(tmp_path: Path):
    entry = {"instance_id": "dev/R2_T20_0", "sha256": "inputsha"}
    cache = BlockCache(tmp_path, "protocol-A")
    count = []

    def fail_once():
        count.append(1)
        return {"instance_id": entry["instance_id"], "seed": 23,
                "valid": False, "error": "ValueError: invalid"}

    args = dict(role="development", entry=entry, seed=23,
                pairs=[["x:destroy", "x:repair"]], pair_hashes={"x": "hash"},
                selection_mode="adaptive", runner=fail_once)
    assert cache.get_or_run(**args)["valid"] is False
    assert cache.get_or_run(**args)["valid"] is False
    assert len(count) == 1
    second = BlockCache(tmp_path, "protocol-A", retry_failed=True)
    args["runner"] = lambda: {"instance_id": entry["instance_id"], "seed": 23,
                              "valid": True, "error": None, "makespan": 100.0}
    assert second.get_or_run(**args)["valid"] is True
    assert len(list((tmp_path / "retries" / "development").glob("*.json"))) == 1
    assert BlockCache(tmp_path, "protocol-A").get_or_run(**args)["makespan"] == 100
    assert stable_hash({"a": 1, "b": 2}) == stable_hash({"b": 2, "a": 1})


def test_holm_adjustment():
    p = holm_adjust([(("a", "b"), .01), (("a", "c"), .04), (("b", "c"), .02)])
    assert p[("a", "b")] == pytest.approx(.03)
    assert p[("b", "c")] == pytest.approx(.04)
    assert p[("a", "c")] == pytest.approx(.04)


def test_pruning_needs_enough_instances():
    x = {"a": [0.0] * 3, "b": [0.2] * 3}
    result = statistical_prune(x, alpha=.05, min_instances=6, practical_gap=.01)
    assert result["pruned"] == []


def test_statistical_pruning_obvious_gap():
    pytest.importorskip("scipy")
    n = 20
    x = {"manual": [0.0] * n, "good": [-.1] * n,
         "bad_a": [0.2] * n, "bad_b": [0.3] * n}
    result = statistical_prune(x, alpha=.05, min_instances=6, practical_gap=.01)
    assert result["best"] == "good"
    assert "bad_a" in result["pruned"]
    assert "bad_b" in result["pruned"]
    assert "good" not in result["pruned"]
