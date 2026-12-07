"""RRCE development batch: reuse Portfolio v1.1, with no solver or candidate changes.

Place beside experiments/rrce/portfolio.py. All four arms are rerun for each
of four predeclared development instances, using seed 23 and 20 s search time.
"""
from __future__ import annotations

import argparse
import csv
import subprocess
from pathlib import Path
from statistics import mean

from . import portfolio as p

ROOT = p.ROOT
DATA = ROOT / 'data/structural_benchmark_v1'
INSTANCE_IDS = tuple(f'development/{family}/R2_T20_0' for family in
                     ('HV-GEOM', 'BASE', 'BOTTLENECK', 'TRAVEL-HIGH'))
SEED = 23
BUDGET = 20.0
PROTOCOL = 'rrce_portfolio_development_batch_v1'


def summarize(rows):
    groups = []
    for label, _ in p.build_conditions():
        arm = [r for r in rows if r['condition'] == label]
        eligible = [r for r in arm if r['comparison_eligible']]
        gaps = [r['gap_to_manual_pct'] for r in eligible]
        groups.append(dict(condition=label, planned=len(INSTANCE_IDS),
                           valid=sum(bool(r['valid']) for r in arm),
                           comparable=len(eligible),
                           mean_gap_pct=mean(gaps) if gaps else None,
                           worst_gap_pct=max(gaps) if gaps else None,
                           wins=sum(g < -1e-8 for g in gaps),
                           ties=sum(abs(g) <= 1e-8 for g in gaps),
                           losses=sum(g > 1e-8 for g in gaps),
                           mean_children=mean(r['iterations_completed'] for r in eligible) if eligible else None,
                           mean_search_seconds=mean(r['runtime_seconds'] for r in eligible) if eligible else None))
    return groups


def run(source: Path, output: Path):
    source, output = source.resolve(), output.resolve()
    if p.PROTOCOL != 'rrce_direct_dr_portfolio_v1_1':
        raise RuntimeError('This batch expects the already installed Portfolio v1.1.')
    if output.exists():
        raise FileExistsError(f'Choose a new --output directory: {output}')
    # Only current candidate sources/config and existing development instances
    # are needed. Do not depend on old Cross Probe or Full Solve result files.
    cfg = p.read_json(source / 'experiment_config.json')
    cfg.update(seed=SEED, search_budget_seconds_per_condition=BUDGET,
               population_size=10, destroy_fraction=.2, max_ls_iterations=20,
               priced_local_search=True, population_acceptance='all',
               diversity_weight=.15, quality_gap=.12, candidate_timeout_ms=1500.0)
    candidate_manifest = source / 'candidates.json'
    candidate_manifest_hash = p.sha256_file(candidate_manifest)
    dataset_manifest = DATA / 'manifest.json'
    entries = {e['instance_id']: e for e in p.read_json(dataset_manifest)['entries']}
    selected = []
    for iid in INSTANCE_IDS:
        entry = entries[iid]
        path = DATA / entry['path']
        digest = p.sha256_file(path)
        if entry['split'] != 'development' or digest != entry['sha256']:
            raise ValueError(f'Unexpected development instance identity: {iid}')
        instance = p.load_instance(path)
        if (instance.robot_count, instance.task_count) != (2, 20):
            raise ValueError(f'Unexpected instance size: {iid}')
        selected.append((iid, path, digest, instance))
    conditions = p.build_conditions()
    try:
        head = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
    except (OSError, subprocess.SubprocessError):
        head = None
    output.mkdir(parents=True, exist_ok=False)
    p.write_json(output / 'manifest.json', dict(
        protocol=PROTOCOL, git_head=head, source=str(source),
        candidate_manifest_sha256=candidate_manifest_hash,
        source_config_sha256=p.sha256_file(source/'experiment_config.json'),
        dataset_manifest_sha256=p.sha256_file(dataset_manifest),
        source_hashes={f.relative_to(ROOT).as_posix():p.sha256_file(f)
                       for f in sorted((ROOT/'src/mrta_rect_coverage').rglob('*.py'))},
        instances=[dict(instance_id=i, path=x.relative_to(ROOT).as_posix(), sha256=h)
                   for i,x,h,_ in selected],
        seed=SEED, budget_seconds=BUDGET, search_boundary='generation_atomic',
        effective_config={k:cfg[k] for k in ('seed','search_budget_seconds_per_condition','population_size',
                          'destroy_fraction','max_ls_iterations','priced_local_search','population_acceptance',
                          'diversity_weight','quality_gap','candidate_timeout_ms')},
        conditions=[dict(condition=label,pairs=pairs) for label,pairs in conditions],
        llm_requests=0, scope='development only; not held-out or statistical confirmation'))
    rows = []
    for iid, path, digest, instance in selected:
        block = []
        folder = output / 'conditions' / iid.split('/')[1]
        local_cfg = dict(cfg, instance_id=iid, instance_path=path.relative_to(ROOT).as_posix(),
                         instance_sha256=digest)
        for label, pairs in conditions:
            print(f'{iid} | {label}', flush=True)
            row = p._run_condition(label, pairs, source, local_cfg, instance)
            # v1.1 writes a fixed instance ID in the result. Replace it with the
            # actual instance used by this batch (no changes to its search logic).
            row.update(instance_id=iid, instance_sha256=digest, seed=SEED)
            block.append(row)
            p.write_json(folder / f'{label}.json', row)
            print(f"  valid={row.get('valid')} makespan={row.get('makespan')} "
                  f"children={row.get('iterations_completed')} "
                  f"{row.get('error') or row.get('protocol_issues') or ''}", flush=True)
        manual = block[0]
        initial = manual.get('initial_population_routes')
        for row in block:
            same = bool(initial) and row.get('initial_population_routes') == initial
            comparable = bool(row.get('valid') and manual.get('valid') and same)
            row.update(initial_population_matches_manual=same, comparison_eligible=comparable,
                       gap_to_manual_pct=(100*(row['makespan']/manual['makespan']-1) if comparable else None))
            p.write_json(folder / f"{row['condition']}.json", row)
            keys = ('instance_id','seed','condition','valid','comparison_eligible','gap_to_manual_pct',
                    'initial_makespan','makespan','iterations_completed','generations_completed',
                    'runtime_seconds','budget_overrun_seconds','end_to_end_seconds','error','protocol_issues')
            rows.append({k:row.get(k) for k in keys})
    groups = summarize(rows)
    p.write_json(output/'summary.json', dict(protocol=PROTOCOL, planned_runs=len(INSTANCE_IDS)*len(conditions),
        valid_runs=sum(bool(r['valid']) for r in rows), comparable_runs=sum(r['comparison_eligible'] for r in rows),
        llm_requests=0, rows=rows, groups=groups))
    with (output/'results.csv').open('w', encoding='utf-8-sig', newline='') as f:
        w=csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
    with (output/'group_summary.csv').open('w', encoding='utf-8-sig', newline='') as f:
        w=csv.DictWriter(f, fieldnames=list(groups[0])); w.writeheader(); w.writerows(groups)
    print(f'Completed {len(rows)} runs. Results: {output}', flush=True)
    for g in groups:
        print(g, flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=p.DEFAULT_SOURCE)
    parser.add_argument('--output', type=Path, default=ROOT/'outputs/rrce_portfolio_development_001')
    args=parser.parse_args()
    run(args.source,args.output)


if __name__ == '__main__':
    main()
