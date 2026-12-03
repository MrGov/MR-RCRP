"""One-step Direct D/R replay on the ten frozen RRCE Cross v2 states.

No provider calls, no full solves, no changes to candidate or host sources.
Run from the project root: python -m mrta_rect_coverage.experiments.rrce_direct_cross
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import random
from statistics import mean
from time import perf_counter
import traceback

from ..core.models import MultiRobotSolution
from ..core.instance_loader import load_instance
from ..heuristics.alns_solver import ALNSConfig
from ..llm.operator_evolution.candidate_execution import CandidateProxy
from ..llm.operator_evolution.candidate_security import code_sha256, validate_candidate_source
from ..llm.operator_evolution.persistent_candidate_execution import PersistentCandidateProxy
from ..heuristics.direct_operator_solver import DirectDROperatorSolver
from ..llm.operator_evolution.direct_registry import GENERATED_NAMES

ROOT = Path(__file__).resolve().parents[3]
INSTANCE_ID = 'development/HV-GEOM/R2_T20_0'
INSTANCE_PATH = ROOT / 'data/structural_benchmark_v1' / (INSTANCE_ID + '.txt')
INSTANCE_SHA = '80d26e9d030281a1df1fd93af043752434969b2bdb20237ce31f85b5cfb37e4b'
STATE_PATH = ROOT / 'configs/rrce_direct_cross_states.json'
LABELS = ('manual', 'seeded', 'novel')
MANUAL_D, MANUAL_R = 'bottleneck_route_destroy', 'regret_k_insertion'
CANDIDATE_SHA = {
    'destroy_seeded': '970ef602dadcc9849818316f1bd0a6a743b00bb41411d7c85afe91118f1eec17',
    'destroy_novel': '6d70cf6d2b78e3c47f685ec780972c8fffd6c5f1f800e8d52a72ff94df803257',
    'repair_seeded': 'd994d7d94a11711e6bac6bd2a5db5fbaf12b1a7fc5212a1097bdce73c76fd78b',
    'repair_novel': 'c7b28906c73e835e2dea8840e35d20be5279146ea66a1d3da5a58fa77dc163bc',
}
STATE_SHA = 'f2b4df3e7796adb3e929dfc70c310a995bcf78b82e26a3a142b1bc33a9ccba54'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')


def clone(routes):
    return MultiRobotSolution(routes=[list(r) for r in routes])


def error():
    return traceback.format_exc()


class ProbeSolver(DirectDROperatorSolver):
    """Record existing worker outcomes without changing D/R or LS decisions."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.probe_calls = []

    def _execute_external(self, external_fn, args):
        starts = getattr(external_fn, 'process_starts', 0)
        outcome = super()._execute_external(external_fn, args)
        self.probe_calls.append({
            'status': outcome.status,
            'error_message': outcome.error_message,
            'wall_time_ms': outcome.wall_time_ms,
            'runtime_ms': outcome.runtime_ms,
            'startup_ms': outcome.startup_ms,
            'process_started': getattr(external_fn, 'process_starts', 0) > starts,
            'execution_stages': outcome.execution_stages,
        })
        return outcome


def invoke(solver, fn, args, seed):
    # Match the existing Direct D/R wrappers: generated programs derive a child
    # RNG from solver.rng; manual programs consume solver.rng directly.
    solver.rng = random.Random(seed)
    solver.insertion_pricer.clear_cache()
    start_fallback = len(solver.fallback_events)
    start_calls = len(solver.probe_calls)
    t = perf_counter()
    value = None
    failure = None
    try:
        value = fn(*args)
    except Exception:
        failure = error()
    elapsed = perf_counter() - t
    fallback = solver.fallback_events[start_fallback:]
    calls = solver.probe_calls[start_calls:]
    return value, {'seconds': elapsed, 'fallback_events': fallback,
                   'worker_calls': calls, 'error': failure,
                   'valid': failure is None and not fallback}


def prepare_candidates(solver, source, stack, timeout):
    records = read(source / 'candidates.json')
    info = {}
    for key, expected in CANDIDATE_SHA.items():
        kind = key.split('_')[0]
        row = {'valid': False}
        try:
            record = records[key]
            # Candidate paths are fixed by the Direct v1 output convention.
            path = source / 'candidates' / (key + '.py')
            text = path.read_text(encoding='utf-8')
            actual = code_sha256(text)
            if actual != expected or actual != record['sha256']:
                raise ValueError(f'{key}: saved source text differs from original candidate or manifest')
            if record.get('file_sha256') and sha(path) != record['file_sha256']:
                raise ValueError(f'{key}: file bytes differ from generation manifest')
            validate_candidate_source(text, kind)
            proxy = PersistentCandidateProxy.from_validated(CandidateProxy(
                path=path, operator_type=kind, expected_code_hash=actual, timeout_ms=timeout))
            stack.callback(proxy.close)
            if kind == 'destroy':
                solver.register_development_destroy(proxy, name=GENERATED_NAMES[key])
            else:
                solver.register_development_repair(proxy, name=GENERATED_NAMES[key])
            row.update(valid=True, source_sha256=actual, file_sha256=sha(path))
        except Exception:
            row['error'] = error()
        info[key] = row
    return info


def summarize(rows, states):
    complete_ids = [s['state_id'] for s in states if sum(
        r['valid'] for r in rows if r['state_id'] == s['state_id']) == 9]
    cells = {}
    for d in LABELS:
        for r in LABELS:
            group = [x for x in rows if x['destroy_label'] == d and x['repair_label'] == r]
            valid = [x for x in group if x['valid']]
            balanced = [x for x in valid if x['state_id'] in complete_ids]
            record = {'valid': len(valid), 'planned': len(group)}
            for k in ('makespan_pre_ls', 'makespan_post_ls', 'pre_gain_pct', 'post_gain_pct',
                      'ls_gain_pp', 'repair_seconds', 'ls_seconds'):
                record['mean_' + k] = mean(x[k] for x in valid) if valid else None
                record['balanced_mean_' + k] = mean(x[k] for x in balanced) if balanced else None
            record['mean_repair_seconds_no_startup'] = (mean(x['repair_seconds'] for x in valid
                if not x['repair_worker_started']) if any(not x['repair_worker_started'] for x in valid) else None)
            cells[d + '/' + r] = record
    interactions = {}
    for metric in ('pre_gain_pct', 'post_gain_pct'):
        if complete_ids:
            a = [[cells[d + '/' + r]['balanced_mean_' + metric] for r in LABELS] for d in LABELS]
            grand = mean(v for row in a for v in row)
            interactions[metric] = [[a[i][j] - mean(a[i]) - mean(a[k][j] for k in range(3)) + grand
                                     for j in range(3)] for i in range(3)]
        else:
            interactions[metric] = None
    return {'planned_cells': len(rows), 'valid_cells': sum(x['valid'] for x in rows),
            'complete_state_ids': complete_ids, 'labels': list(LABELS),
            'pair_summary': cells, 'interaction_pp_on_complete_states': interactions,
            'llm_requests': 0, 'full_solves': 0}


def run(source, out):
    if sha(INSTANCE_PATH) != INSTANCE_SHA:
        raise ValueError('Instance bytes differ from the frozen HV-GEOM/R2_T20_0 instance')
    if sha(STATE_PATH) != STATE_SHA:
        raise ValueError('Frozen states file differs from the original Cross v2 file')
    states = read(STATE_PATH)
    config = read(source / 'experiment_config.json')
    if (config['seed'], config['destroy_fraction'], config['max_ls_iterations']) != (23, .2, 20):
        raise ValueError('Expected the original Direct D/R v1 Debug settings')
    configured_path = (ROOT / config['instance_path']).resolve()
    if configured_path != INSTANCE_PATH.resolve():
        raise ValueError('Direct v1 instance path does not match the historical HV-GEOM instance')
    inst = load_instance(INSTANCE_PATH)
    solver = ProbeSolver(inst, constructor='spatial_sort', config=ALNSConfig.enhanced(
        iterations=1, random_seed=23, destroy_fraction=.2, priced_local_search=True,
        local_search_max_iterations=20, segment_length=10), population_size=10,
        diversity_weight=.15, quality_gap=.12, acceptance_mode='all')
    # Preflight all ten parent routes, and independently re-evaluate their objectives.
    for state in states:
        parent = clone(state['routes'])
        if state['instance_id'] != INSTANCE_ID or not solver._is_valid_full_solution(parent):
            raise ValueError('Invalid frozen parent: ' + state['state_id'])
        if abs(solver.solution_evaluator.evaluate(parent).makespan - state['makespan']) > 1e-8:
            raise ValueError('Frozen parent makespan differs: ' + state['state_id'])
    out.mkdir(parents=True, exist_ok=False)
    save(out / 'states.json', states)
    rows, destroys = [], []
    with ExitStack() as stack:
        info = prepare_candidates(solver, source, stack, float(config['candidate_timeout_ms']))
        save(out / 'manifest.json', {
            'protocol': 'rrce_direct_cross_v1', 'instance_id': INSTANCE_ID,
            'instance_sha256': INSTANCE_SHA, 'source_states_sha256': STATE_SHA,
            'source_run': str(source), 'candidate_manifest_sha256': sha(source / 'candidates.json'),
            'candidates': info, 'state_seeds': [s['seed'] for s in states],
            'remove_count': 4, 'ls_max_iterations': 20, 'candidate_timeout_ms': config['candidate_timeout_ms'],
            'rng': 'Reset solver RNG to state seed separately for D and R; generated wrapper draws a child seed.',
            'timing': 'D measured once per state and reused; host pricer cache cleared before D, R, LS. Persistent workers reused, startup flagged. Diagnostic only.',
            'llm_requests': 0, 'full_solves': 0, 'script_sha256': sha(Path(__file__)),
        })
        with (out / 'cells.jsonl').open('w', encoding='utf-8') as cf, (out / 'destroy_calls.jsonl').open('w', encoding='utf-8') as df:
            for state in states:
                parent = clone(state['routes'])
                pe = solver.solution_evaluator.evaluate(parent)
                seed = int(state['seed'])
                for d in LABELS:
                    dn = MANUAL_D if d == 'manual' else GENERATED_NAMES['destroy_' + d]
                    dr = {'state_id': state['state_id'], 'destroy_label': d, 'destroy': dn,
                          'seed': seed, 'valid': False}
                    partial = removed = partial_eval = None
                    if dn not in solver.destroy_ops:
                        dr.update(error='Candidate registration failed', registration=info.get('destroy_' + d))
                    else:
                        value, details = invoke(solver, solver.destroy_ops[dn], (clone(parent.routes), pe, 4), seed)
                        dr.update(details)
                        if dr['valid']:
                            try:
                                partial, removed = value
                                if (len(removed) != 4 or not solver._is_valid_destroy_partition(parent, partial, removed)
                                    or partial.routes != [[t for t in route if t not in set(removed)] for route in parent.routes]):
                                    raise ValueError('Invalid removal count, partition, membership or retained order')
                                partial_eval = solver.solution_evaluator.evaluate_partial(partial)
                                dr.update(removed_tasks=list(removed), partial_routes=[list(x) for x in partial.routes],
                                          partial_makespan=partial_eval.makespan)
                            except Exception:
                                dr.update(valid=False, error=error())
                    destroys.append(dr)
                    df.write(json.dumps(dr, ensure_ascii=False, allow_nan=False) + '\n'); df.flush()
                    for r in LABELS:
                        rn = MANUAL_R if r == 'manual' else GENERATED_NAMES['repair_' + r]
                        row = {'state_id': state['state_id'], 'origin': state['origin'], 'seed': seed,
                               'destroy_label': d, 'repair_label': r, 'destroy': dn, 'repair': rn,
                               'parent_makespan': pe.makespan, 'valid': False,
                               'destroy_seconds': dr.get('seconds'), 'destroy_record': dr}
                        if not dr['valid']:
                            row.update(status='destroy_failed', error=dr.get('error'))
                        elif rn not in solver.repair_ops:
                            row.update(status='repair_registration_failed', registration=info.get('repair_' + r))
                        else:
                            repaired, details = invoke(solver, solver.repair_ops[rn],
                                (clone(partial.routes), list(removed), partial_eval), seed)
                            row.update(repair_seconds=details['seconds'], repair_record=details,
                                       repair_worker_started=any(c['process_started'] for c in details['worker_calls']))
                            if not details['valid']:
                                row.update(status='repair_failed', error=details.get('error'))
                            else:
                                try:
                                    if not solver._is_valid_full_solution(repaired):
                                        raise ValueError('Repair returned an incomplete or invalid solution')
                                    retained = set(removed)
                                    if [[t for t in route if t not in retained] for route in repaired.routes] != partial.routes:
                                        raise ValueError('Repair changed retained membership or order')
                                    before = solver.solution_evaluator.evaluate(repaired)
                                    row.update(makespan_pre_ls=before.makespan, routes_pre_ls=[list(x) for x in repaired.routes])
                                    solver.insertion_pricer.clear_cache()
                                    t = perf_counter()
                                    child, after = solver._run_local_search(clone(repaired.routes), max_iterations=20)
                                    row['ls_seconds'] = perf_counter() - t
                                    if not solver._is_valid_full_solution(child):
                                        raise ValueError('LS returned invalid solution')
                                    if abs(solver.solution_evaluator.evaluate(child).makespan - after.makespan) > 1e-8:
                                        raise ValueError('LS objective recheck failed')
                                    pre = 100 * (pe.makespan - before.makespan) / pe.makespan
                                    post = 100 * (pe.makespan - after.makespan) / pe.makespan
                                    row.update(valid=True, status='success', makespan_post_ls=after.makespan,
                                        routes_post_ls=[list(x) for x in child.routes], pre_gain_pct=pre,
                                        post_gain_pct=post, ls_gain_pp=post-pre)
                                except Exception:
                                    row.update(valid=False, status='evaluation_or_ls_failed', error=error())
                        rows.append(row)
                        cf.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n'); cf.flush()
                print(f"{state['state_id']}: {sum(r['valid'] for r in rows if r['state_id'] == state['state_id'])}/9 valid", flush=True)
    summary = summarize(rows, states)
    summary['destroy_calls'] = len(destroys)
    summary['valid_destroy_calls'] = sum(x['valid'] for x in destroys)
    save(out / 'summary.json', summary)
    print(f"Cross complete: {summary['valid_cells']}/{summary['planned_cells']} valid; {out}", flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', type=Path, default=ROOT / 'outputs/direct_dr_evolution_v1')
    p.add_argument('--output', type=Path, default=ROOT / 'outputs/direct_dr_cross_001')
    a = p.parse_args()
    run(a.source.resolve(), a.output.resolve())


if __name__ == '__main__':
    main()
