"""Offline controlled D/R cross-play; no LLM, no full ALNS rollouts.

Run as a module from the MR-RCRP project root. Only new output files are written.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from copy import deepcopy
import hashlib
from itertools import combinations
import json
import math
from pathlib import Path
import random
from statistics import mean
from time import perf_counter


EPS = 1e-9


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, value):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False), encoding='utf-8')
    tmp.replace(path)


def route_identity(solution):
    # Same equivalence convention as PopulationPairSolver (homogeneous robots).
    return tuple(sorted(tuple(r) for r in solution.routes))


def ownership(solution):
    return {t: r for r, route in enumerate(solution.routes) for t in route}


def state_ids(evaluation):
    return {t: s for route in evaluation.route_evaluations
            for t, s in zip(route.route_task_ids, route.chosen_state_ids)}


def probe_state(solver, parent, policies, kernel_factory, *, width, price_cap, seed):
    """One destruction per D; each R sees independent copies of identical output.

    The verified V3 kernel starts its price/call accounting at destroy(), and
    repair() continues that record. Copy this prefix into a fresh repair kernel
    so all cross-pairs share the same remaining price cap as native pairs.
    """
    evaluator = solver.solution_evaluator
    before = evaluator.evaluate(parent)
    if not math.isfinite(before.makespan) or before.makespan <= 0:
        raise ValueError('Expected positive finite parent makespan')
    original_owner = ownership(parent)
    original_states = state_ids(before)
    target = max(1, int(solver.config.destroy_fraction * solver.instance.task_count))
    rows = []
    for d, dp in policies.items():
        solver.rng.seed(seed)  # common initial random stream for each D
        dk = kernel_factory(solver, dp, width=width, price_cap=price_cap)
        start = perf_counter()
        try:
            partial, removed = dk.destroy(deepcopy(parent), deepcopy(before), target)
            if not solver._is_valid_destroy_partition(parent, partial, removed):
                raise ValueError('Invalid destroy partition')
            if len(removed) != target:
                raise ValueError('Destroy count differs from fixed scoring contract')
            partial_eval = evaluator.evaluate_partial(partial)
            if dk._active_record is None:
                raise RuntimeError('V3 kernel accounting contract changed')
            prefix = deepcopy(dk._active_record)
            repair_rng = solver.rng.getstate()
            destruction = dict(
                removed=list(removed), partial_routes=deepcopy(partial.routes),
                partial_costs=list(partial_eval.per_robot_costs),
                released_by_robot=[a-b for a,b in zip(before.per_robot_costs, partial_eval.per_robot_costs)],
                removed_by_robot=[sum(original_owner[t] == r for t in removed)
                                  for r in range(len(parent.routes))],
                destroy_events=deepcopy(dk.events),
                destroy_prices=prefix['price_requests'],
                destroy_seconds=perf_counter()-start,
            )
        except Exception as exc:
            for r in policies:
                rows.append(dict(destroy=d, repair=r, valid=False, error_phase='destroy',
                                 error=f'{type(exc).__name__}: {exc}'))
            continue
        for r, rp in policies.items():
            solver.rng.setstate(repair_rng)
            rk = kernel_factory(solver, rp, width=width, price_cap=price_cap)
            rk._active_record = deepcopy(prefix)
            start = perf_counter()
            row = dict(destroy=d, repair=r, before=before.makespan,
                       before_costs=list(before.per_robot_costs), **destruction)
            try:
                child = rk.repair(deepcopy(partial), list(removed), deepcopy(partial_eval))
                if not solver._is_valid_full_solution(child):
                    raise ValueError('Invalid repaired solution')
                final = evaluator.evaluate(child)
                if not math.isfinite(final.makespan):
                    raise ValueError('Nonfinite repaired makespan')
                rec = rk.records[-1]
                if rec['status'] != 'complete':
                    raise RuntimeError('Repair did not complete')
                dest = ownership(child)
                changed = state_ids(final)
                moved = [t for t in removed if original_owner[t] != dest[t]]
                row.update(valid=True, error=None, after=final.makespan,
                           gain=(before.makespan-final.makespan)/before.makespan,
                           after_costs=list(final.per_robot_costs),
                           after_routes=deepcopy(child.routes),
                           moved_tasks=moved, migration_rate=len(moved)/len(removed),
                           changed_state_tasks=[t for t in original_states if changed[t] != original_states[t]],
                           repair_events=rk.events, record=rec,
                           repair_prices=rec['price_requests']-prefix['price_requests'])
            except Exception as exc:
                row.update(valid=False, error_phase='repair', error=f'{type(exc).__name__}: {exc}',
                           repair_events=rk.events, records=rk.records)
            row['repair_seconds'] = perf_counter()-start
            rows.append(row)
    return rows


def interaction(matrix):
    """Balanced two-way additive residual, in the same units as matrix."""
    n, m = len(matrix), len(matrix[0])
    row = [mean(x) for x in matrix]
    col = [mean(matrix[i][j] for i in range(n)) for j in range(m)]
    grand = mean(row)
    return [[matrix[i][j]-row[i]-col[j]+grand for j in range(m)] for i in range(n)]


def summarize(rows, labels):
    """Only complete state matrices enter comparisons; equal weight per instance."""
    groups = {}
    for row in rows:
        groups.setdefault((row['instance_id'], row['state_id']), []).append(row)
    matrices = []
    incomplete = []
    for (inst, state), records in groups.items():
        grid = {(r['destroy'], r['repair']): r for r in records if r['valid']}
        if len(records) != len(labels)**2 or len(grid) != len(labels)**2:
            incomplete.append(dict(instance_id=inst, state_id=state))
            continue
        mat = [[grid[d,r]['gain'] for r in labels] for d in labels]
        res = interaction(mat)
        matrices.append(dict(instance_id=inst,state_id=state,gain=mat,interaction=res))
    n = len(labels)
    result = dict(labels=labels, attempted_cells=len(rows), valid_cells=sum(r['valid'] for r in rows),
                  complete_states=len(matrices), incomplete_states=incomplete, states=matrices)
    if not matrices:
        return {**result, 'mean_gain': None, 'mean_interaction': None, 'rank_reversals': []}
    by_instance = {}
    for item in matrices:
        by_instance.setdefault(item['instance_id'], []).append(item)
    def average(field):
        return [[mean(mean(s[field][i][j] for s in ss) for ss in by_instance.values())
                 for j in range(n)] for i in range(n)]
    a = average('gain')
    reversals = []
    for i,k in combinations(range(n),2):
        for j,l in combinations(range(n),2):
            count = sum((s['gain'][i][j]-s['gain'][i][l] > EPS and
                         s['gain'][k][j]-s['gain'][k][l] < -EPS) or
                        (s['gain'][i][j]-s['gain'][i][l] < -EPS and
                         s['gain'][k][j]-s['gain'][k][l] > EPS) for s in matrices)
            reversals.append(dict(destroy=[labels[i],labels[k]],repair=[labels[j],labels[l]],
                                  count=count, states=len(matrices)))
    return {**result, 'mean_gain':a, 'mean_interaction':average('interaction'),
            'destroy_mean':[mean(r) for r in a],
            'repair_mean':[mean(a[i][j] for i in range(n)) for j in range(n)],
            'native_mean':mean(a[i][i] for i in range(n)),
            'cross_mean':mean(a[i][j] for i in range(n) for j in range(n) if i!=j),
            'rank_reversals':reversals,
            'cross_better_than_native_states_by_destroy':{
                labels[i]:sum(max(s['gain'][i][j] for j in range(n) if j!=i) > s['gain'][i][i]+EPS
                              for s in matrices) for i in range(n)},
            'complete_states_by_instance':{k:len(v) for k,v in by_instance.items()}}


def sample_states(solver, manual, count, seed):
    """Fixed common panel: manual final + diverse initialization + perturbations."""
    pop, _ = solver._initialize_population()
    pop = sorted(pop, key=lambda x: x.evaluation.makespan)
    states, seen = [], set()
    def add(sol, origin):
        if not solver._is_valid_full_solution(sol):
            raise ValueError('Invalid panel state')
        key = route_identity(sol)
        if key in seen or len(states) >= count:
            return
        seen.add(key)
        states.append((deepcopy(sol), origin))
    add(manual, 'manual_final')
    take = min(len(pop), count//2)
    for j in range(take):
        idx = round(j*(len(pop)-1)/max(1,take-1))
        add(pop[idx].solution, 'initial_population')
    solver.rng.seed(seed)
    for j in range(100*count):
        if len(states) >= count:
            break
        add(solver._perturb(manual, 1+j%3), 'manual_perturbed')
    if len(states) != count:
        raise ValueError(f'Only {len(states)} distinct states available; requested {count}')
    return states


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-dir', required=True, type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--pairs', nargs='+', required=True)
    parser.add_argument('--states-per-instance', type=int, default=10)
    parser.add_argument('--state-seed', type=int, default=23)
    parser.add_argument('--allow-source-drift', action='store_true', help='Explicitly allow changed host files; logged in manifest')
    args = parser.parse_args(argv)
    if len(args.pairs)<2 or len(set(args.pairs))!=len(args.pairs) or args.states_per_instance<2:
        parser.error('Need at least two distinct pairs and two states')
    # Use the exact checked V3 interfaces, without instantiating its controller.
    from .structural_evolution_v3 import ROOT, SOURCE_FILES, instance
    from ..core.models import MultiRobotSolution
    from ..heuristics.alns_solver import ALNSConfig
    from ..heuristics.population_alns import PopulationPairSolver
    from ..heuristics.structural_search import StructuralExecutor, StructuralKernel
    from ..llm.operator_evolution.structural_policy import validate_score_source

    run = (ROOT/args.run_dir).resolve()
    out = (ROOT/args.output_dir).resolve()
    if out == run or out.is_relative_to(run) or run.is_relative_to(out):
        raise ValueError('Probe output must be independent of source run')
    if out.exists():
        raise FileExistsError(f'Use a new probe output directory: {out}')
    cfg = read(run/'config.json')
    if cfg.get('evaluation_engine')!='population_racing_v3':
        raise ValueError('Expected a V3 population racing archive')
    entries = read(run/'entries.json')['development']
    if not entries or any(e['split']!='development' for e in entries):
        raise ValueError('Development entries only')
    archive = read(run/'archive.json')
    old = read(run/'source_hashes.json')
    current = {p:sha(ROOT/p) for p in SOURCE_FILES}
    drift = sorted(p for p in set(old)|set(current) if old.get(p)!=current.get(p))
    if drift and not args.allow_source_drift:
        raise ValueError(f'Host source drift: {drift}. Use matching V3 checkout or explicitly --allow-source-drift.')
    artifacts = {}
    for name in args.pairs:
        a = archive[name]
        if a.get('origin')!='llm' or not a.get('valid') or a.get('evaluation_status')!='fully_evaluated':
            raise ValueError(f'{name}: expected fully evaluated valid LLM score pair')
        # Exact byte verification works with Windows CRLF and relative paths.
        paths = {}
        for key,hkey in [('source','hash'),('policy_source','policy_hash')]:
            p = (ROOT/Path(a[key].replace('\\','/'))).resolve()
            if not p.is_relative_to(run) or sha(p)!=a[hkey]:
                raise ValueError(f'{name}: {key} is outside source run or hash differs')
            paths[key] = p
        validate_score_source(paths['policy_source'].read_text(encoding='utf-8'))
        artifacts[name] = dict(source=str(paths['source']),hash=a['hash'],policy_hash=a['policy_hash'])
    manual_path = run/'development'/'manual.json'
    manual_rows = {(r['instance_id'],r['seed']):r for r in read(manual_path)['rows'] if r['valid']}
    baseline_seed = cfg['seeds'][0]
    out.mkdir(parents=True, exist_ok=False)
    write(out/'manifest.json', dict(protocol='rrce_cross_probe_v1', source_run=str(run),
          source_hashes=current, source_drift=drift, script_hash=sha(__file__), artifacts=artifacts,
          config_hash=sha(run/'config.json'), entries_hash=sha(run/'entries.json'),
          manual_hash=sha(manual_path), entries=entries, pairs=args.pairs,
          states_per_instance=args.states_per_instance,state_seed=args.state_seed,manual_seed=baseline_seed,
          beam_width=cfg['beam_width'],price_cap=cfg['price_cap'],destroy_fraction=.2,
          scope='one destroy + one repair, before local search; no LLM; no full solve',
          timing_note='Shared DP/pricing caches and warm workers; cell timing diagnostic only.'))
    rows, panel = [], []
    with ExitStack() as stack, (out/'cells.jsonl').open('w',encoding='utf-8') as stream:
        policies = {n:stack.enter_context(StructuralExecutor(a['source'],expected_hash=a['hash']))
                    for n,a in artifacts.items()}
        for eidx,e in enumerate(entries):
            inst = instance(e)
            seed = args.state_seed + 100000*eidx
            solver = PopulationPairSolver(inst, constructor=cfg['constructor'],
                config=ALNSConfig.enhanced(iterations=1,max_runtime_seconds=None,random_seed=seed,
                    priced_local_search=True,segment_length=10,destroy_fraction=.2,capture_operator_states=False),
                population_size=int(cfg.get('population_size',10)),
                diversity_weight=float(cfg.get('diversity_weight',.15)),
                quality_gap=float(cfg.get('quality_gap',.12)),
                acceptance_mode=cfg.get('population_acceptance','all'))
            baseline = manual_rows[e['instance_id'],baseline_seed]
            manual = MultiRobotSolution(routes=baseline['routes'])
            if not math.isclose(solver.solution_evaluator.evaluate(manual).makespan,baseline['makespan'],rel_tol=1e-9,abs_tol=1e-9):
                raise ValueError('Archived manual makespan differs under current evaluator')
            states = sample_states(solver,manual,args.states_per_instance,seed)
            for sidx,(parent,origin) in enumerate(states):
                sid = f's{sidx+1:03d}'
                panel.append(dict(instance_id=e['instance_id'],state_id=sid,origin=origin,
                                  routes=parent.routes,makespan=solver.solution_evaluator.evaluate(parent).makespan,
                                  seed=seed+sidx))
                write(out/'states.json',panel)
                block = probe_state(solver,parent,policies,StructuralKernel,width=cfg['beam_width'],
                                    price_cap=cfg['price_cap'],seed=seed+sidx)
                for row in block:
                    row.update(instance_id=e['instance_id'],state_id=sid,origin=origin)
                    stream.write(json.dumps(row,ensure_ascii=False,allow_nan=False)+'\n')
                stream.flush()
                rows.extend(block)
                print(json.dumps(dict(stage='cross_probe',instance=e['instance_id'],state=sid,
                      valid=sum(r['valid'] for r in block),total=len(block))),flush=True)
    report = summarize(rows,args.pairs)
    report['status'] = 'complete' if all(r['valid'] for r in rows) else 'incomplete'
    write(out/'summary.json',report)
    print(json.dumps(dict(stage='cross_probe_complete',status=report['status'],
                          complete_states=report['complete_states'],output=str(out))),flush=True)
    return 0 if report['status']=='complete' else 2


if __name__ == '__main__':
    raise SystemExit(main())
