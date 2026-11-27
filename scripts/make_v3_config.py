"""Generate V3 formal-development JSON from structural_benchmark_v1/manifest.json.

Only existing split='development' entries may be selected. Explicit reserved
IDs are excluded. This script does not call an LLM or run an ALNS solver.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="configs/structural_evolution_population_v3.json")
    p.add_argument("--out", required=True, help="new JSON configuration path")
    p.add_argument("--output-dir", required=True, help="new and unused experiment directory")
    p.add_argument("--sizes", type=int, nargs="+", default=[20, 40, 60, 80, 100])
    p.add_argument("--replicates", type=int, nargs="+", default=[0])
    p.add_argument("--scenarios", nargs="+", default=None)
    args = p.parse_args()

    base_path = ROOT / args.base
    cfg = json.loads(base_path.read_text(encoding="utf-8"))
    manifest = json.loads((ROOT / "data/structural_benchmark_v1/manifest.json").read_text(encoding="utf-8"))
    reserved = set(cfg["reserved"])
    scenarios = set(args.scenarios) if args.scenarios else None
    choices = [
        e for e in manifest["entries"]
        if e["split"] == "development"
        and int(e["n_tasks"]) in args.sizes
        and int(e["replicate"]) in args.replicates
        and (scenarios is None or e["scenario"] in scenarios)
        and e["instance_id"] not in reserved
    ]
    if len(choices) < 2:
        raise ValueError("Need at least two Development instances for this configuration")
    choices.sort(key=lambda e: (e["n_tasks"], e["scenario"], e["replicate"], e["instance_id"]))
    cfg["development"] = [e["instance_id"] for e in choices]
    cfg["output_dir"] = args.output_dir
    cfg.setdefault("racing", {})["mode"] = "statistical"
    cfg["racing"]["debug_skip_reserved"] = False
    target = ROOT / args.out
    if target.exists():
        raise FileExistsError(f"Refusing to overwrite existing configuration: {target}")
    if (ROOT / cfg["output_dir"]).exists():
        raise FileExistsError("Output experiment directory already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Created {target}, development={len(choices)}, reserved={len(reserved)}")
    print("These are Development-only records, not independent test-set cases.")


if __name__ == "__main__":
    main()
