"""Phase 2 pilot: measured feedback, one-role generation, paired local replay.

No change to V3, its archives or its full-solve evaluation protocol.
"""
from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from dataclasses import replace
from itertools import combinations
import json
import math
from pathlib import Path
from statistics import mean
from time import perf_counter

from . import rrce_cross_probe
from .rrce_cross_probe import EPS, read, sha, write, summarize, probe_state

NAMES = {'destroy': 'score_destroy_candidate', 'repair': 'score_repair_option'}


def functions(source):
    """Preserve the original function text, not ast.unparse's rewritten version."""
    return {n.name: ast.get_source_segment(source, n) for n in ast.parse(source).body
            if isinstance(n, ast.FunctionDef)}


def splice(parent, reply, role, validate):
    """Accept exactly one requested definition; reuse the complete V3 validator."""
    validate(parent)
    name = NAMES[role]
    fixed = NAMES['repair' if role == 'destroy' else 'destroy']
    tree = ast.parse(reply)
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    if len(nodes) != 1 or nodes[0].name != name:
        raise ValueError(f'Expected exactly one function: {name}')
    # Preserve all reply statements for the existing validator to reject extras.
    # Reject cross-role references: changing one role must not change the other.
    for source, opposite in ((functions(parent)[fixed], name), (reply, fixed)):
        if any(isinstance(n, ast.Name) and n.id == opposite for n in ast.walk(ast.parse(source))):
            raise ValueError('Cross-role function dependency is not supported')
    merged = 'import math\n\n' + functions(parent)[fixed] + '\n\n' + reply.strip() + '\n'
    validate(merged)
    if functions(merged)[fixed] != functions(parent)[fixed]:
        raise ValueError('Frozen function changed')
    return merged


def feedback(rows, labels, parent, role):
    """Use balanced complete panels, never infer a gain for a failed cell."""
    summary = summarize(rows, labels)
    if not summary['complete_states'] or summary['incomplete_states']:
        raise ValueError('Refinement requires complete cross-probe matrices')
    idx = labels.index(parent)
    gain, interaction = summary['mean_gain'], summary['mean_interaction']
    # Repair refinement holds the row fixed; destroy refinement holds the column fixed.
    coord = (lambda j: (idx, j)) if role == 'repair' else (lambda j: (j, idx))
    alt = max((j for j in range(len(labels)) if j != idx),
              key=lambda j: gain[coord(j)[0]][coord(j)[1]])
    i, j = coord(alt)
    by = defaultdict(dict)
    for r in rows:
        key = (r['instance_id'], r['state_id'])
        cell = (r['destroy'], r['repair'])
        if cell in by[key] or not r['valid'] or not math.isfinite(r['gain']):
            raise ValueError('Duplicate, failed or nonfinite cross-probe cell')
        by[key][cell] = r
    def compact(r):
        return {k: r[k] for k in ('destroy','repair','before','before_costs','removed',
                'removed_by_robot','partial_routes','partial_costs','released_by_robot','after','after_costs','after_routes',
                'moved_tasks','migration_rate','changed_state_tasks')}
    cases = []
    alternatives = []
    for a in range(len(labels)):
        if a == idx:
            continue
        u,v = coord(a)
        deltas = []
        for key, grid in by.items():
            base, other = grid[parent,parent], grid[labels[u],labels[v]]
            delta = other['gain']-base['gain']
            deltas.append(delta)
            cases.append(dict(instance_id=key[0], state_id=key[1],
                              delta_gain=delta, native=compact(base), alternative=compact(other)))
        alternatives.append(dict(id=labels[a], mean_gain=gain[u][v], interaction=interaction[u][v],
                                 better=sum(d>EPS for d in deltas), worse=sum(d<-EPS for d in deltas)))
    # Keep the strongest positive and negative counterexamples across the panel.
    ordered = sorted(cases, key=lambda x: (x['delta_gain'],x['instance_id'],x['state_id']))
    examples = [ordered[-1]] + ([ordered[0]] if len(ordered)>1 else [])
    distances = []
    repair_similarity = []
    for a,b in combinations(labels,2):
        values = []
        for grid in by.values():
            x,y = set(grid[a,a]['removed']),set(grid[b,b]['removed'])
            values.append(1-len(x & y)/len(x | y))
        distances.append(dict(destroy=[a,b], mean_jaccard_distance=mean(values),
                              identical_states=sum(v==0 for v in values)))
        repair_similarity.append(dict(repair=[a,b], identical_outputs=sum(
            grid[d,a]['after_routes']==grid[d,b]['after_routes'] for grid in by.values() for d in labels),
            comparisons=len(by)*len(labels)))
    return dict(role=role,parent=parent,alternative=labels[alt],states=len(by),
                instances=len({k[0] for k in by}), native_mean_gain=gain[idx][idx],
                alternative_mean_gain=gain[i][j], native_interaction=interaction[idx][idx],
                alternatives=alternatives, destroy_diversity=distances,
                repair_similarity=repair_similarity, examples=examples)


# Only the requested scoring interface is repeated here, not the V3 generation engine.
CONTRACT = {
'destroy': '''def score_destroy_candidate(candidate, context):
Candidate: kind (single/window), tasks (tuple of IDs), size, robot, position (ints),
released (exact removal saving), makespan, total (after this candidate's removal),
processing, min_processing, incoming (floats), entry, exit (coordinate tuples).
Context: costs (tuple of original robot costs), makespan, total, remove_count, remove_limit.
Host ranks singletons and contiguous 2-3 task windows, then greedily picks nonoverlapping
candidates to fill the fixed target. Do not add singleton savings to estimate joint savings.''',
'repair': '''def score_repair_option(option, branch_context, global_context):
Option: task, robot, position, bottleneck (ints), cost (destination route cost after insertion),
makespan, total (resulting exact max and sum), delta_cost, delta_makespan,
best_makespan, best_total, regret_makespan, regret_total (second-best minus best for this task
in this branch; total regret may be negative), route_length (int).
Branch context: costs (tuple), makespan, total, remaining_count, branch (int).
Global context: depth, width, prices_remaining, branch_count (ints).
Host ranks all exact offered insertions globally and retains at most width actions.
The runtime repair interface does NOT contain original ownership or destroy history.'''}


def prompt_for(parent_source, alternative_source, report):
    role = report['role']
    return (f'Refine ONLY the {role} scoring function for multi-robot rectangular coverage routing.\n'
            'The other function is frozen by the host. Minimize full-solve makespan; local probe gains '
            'are diagnostic, not full-solve fitness. Use the measured comparisons to change concrete '
            'decisions, not merely rescale scores. Do not assume the alternative is always better. '
            'Avoid copying instance-specific task IDs or numerical values from the diagnostic cases.\n'
            'Return exactly one finite scalar per item; higher is better. Use only the listed keys, '
            'even with dict.get. No IO, mutation, reflection, global state, hardcoded IDs, cross-role '
            'calls, decorators, annotations or extra top-level definitions; optional import math. '
            'Keep arithmetic bounded (150 ms per batch). Return one Python code block containing '
            'ONLY the requested function with a short docstring.\n\n'
            + CONTRACT[role] + '\n\nPARENT PAIR:\n' + parent_source
            + '\n\nALTERNATIVE ROLE:\n' + alternative_source
            + '\n\nMEASURED FEEDBACK (gains are fractions; positive is better; examples are diagnostics, '
            'not runtime fields):\n' + json.dumps(report, ensure_ascii=True, separators=(',',':')))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--probe-dir', required=True, type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--parent', required=True)
    parser.add_argument('--role', required=True, choices=NAMES)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--generate', action='store_true', help='One paid LLM request, then local replay')
    mode.add_argument('--reply', type=Path, help='Use a one-function Python file instead of the API')
    args = parser.parse_args(argv)
    from .structural_evolution_v3 import ROOT, SOURCE_FILES, instance
    from ..llm.operator_evolution.structural_policy import validate_score_source, assemble_score_source

    probe = (ROOT/args.probe_dir).resolve()
    out = (ROOT/args.output_dir).resolve()
    manifest = read(probe/'manifest.json')
    run = Path(manifest['source_run']).resolve()
    if manifest['protocol'] != 'rrce_cross_probe_v1' or manifest['source_drift']:
        raise ValueError('Expected an unchanged Phase 1 protocol')
    if out.exists() or any(out.is_relative_to(p) or p.is_relative_to(out) for p in (probe,run)):
        raise ValueError('Use a new output directory outside both input runs')
    current = {p:sha(ROOT/p) for p in SOURCE_FILES}
    if sha(rrce_cross_probe.__file__) != manifest['script_hash']:
        raise ValueError('Phase 1 probe implementation changed')
    if current != manifest['source_hashes']:
        raise ValueError('V3 source drift since cross-probe')
    for p,key in [('config.json','config_hash'),('entries.json','entries_hash'),
                  ('development/manual.json','manual_hash')]:
        if sha(run/p) != manifest[key]:
            raise ValueError(f'Source run drift: {p}')
    cfg = read(run/'config.json')
    archive = read(run/'archive.json')
    labels = manifest['pairs']
    rows = [json.loads(line) for line in (probe/'cells.jsonl').read_text(encoding='utf-8').splitlines()]
    panel = read(probe/'states.json')
    expected = {(s['instance_id'],s['state_id'],d,r) for s in panel for d in labels for r in labels}
    actual = {(r['instance_id'],r['state_id'],r['destroy'],r['repair']) for r in rows}
    if actual != expected or len(rows)!=len(expected):
        raise ValueError('Cross-probe rows do not match the frozen panel')
    if len(labels)<2 or len(set(labels))!=len(labels) or args.parent not in labels:
        raise ValueError('Need distinct probe labels and a parent in that panel')
    states = {(s['instance_id'],s['state_id']):s for s in panel}
    if len(states)!=len(panel) or not panel:
        raise ValueError('Invalid frozen state panel')
    blocks = {}
    for row in rows:
        key = (row['instance_id'],row['state_id'])
        if not row['valid'] or not math.isclose(row['before'],states[key]['makespan'],rel_tol=1e-9):
            raise ValueError(f'Invalid historical probe: {key}')
        if not math.isclose(row['gain'],(row['before']-row['after'])/row['before'],abs_tol=EPS):
            raise ValueError(f'Historical gain mismatch: {key}')
        signature = tuple(row[k] for k in ('removed','partial_routes','partial_costs','destroy_prices'))
        block = (*key,row['destroy'])
        if blocks.setdefault(block,signature)!=signature:
            raise ValueError(f'Historical destruction is not fixed: {block}')
    report = feedback(rows, labels, args.parent, args.role)
    report['full_solve_protocol'] = {k:cfg[k] for k in ('population_size','seconds_per_task','beam_width','price_cap')}
    for case in report['examples']:
        case['parent_routes'] = states[case['instance_id'],case['state_id']]['routes']
    sources = {}
    for label in labels:
        a = archive[label]
        if a.get('origin')!='llm' or not a.get('valid') or a.get('evaluation_status')!='fully_evaluated':
            raise ValueError(f'Invalid archived parent: {label}')
        p = (ROOT/Path(a['policy_source'].replace('\\','/'))).resolve()
        if not p.is_relative_to(run) or sha(p)!=a['policy_hash'] or a['policy_hash']!=manifest['artifacts'][label]['policy_hash']:
            raise ValueError(f'Policy source drift: {label}')
        executable = (ROOT/Path(a['source'].replace('\\','/'))).resolve()
        if (not executable.is_relative_to(run) or sha(executable)!=a['hash']
                or a['hash']!=manifest['artifacts'][label]['hash']):
            raise ValueError(f'Executable source drift: {label}')
        sources[label] = p.read_text(encoding='utf-8')
        validate_score_source(sources[label])
        if executable.read_text(encoding='utf-8') != assemble_score_source(sources[label]):
            raise ValueError(f'Archived assembled source differs: {label}')
    parent = sources[args.parent]
    prompt = prompt_for(parent, functions(sources[report['alternative']])[NAMES[args.role]], report)
    out.mkdir(parents=True, exist_ok=False)
    write(out/'feedback.json',report)
    write(out/'manifest.json',dict(protocol='rrce_refine_v1',probe=str(probe),parent=args.parent,
        role=args.role, input_hashes={p:sha(probe/p) for p in ('manifest.json','cells.jsonl','states.json')},
        source_hashes=current,script_hash=sha(__file__),probe_script_hash=sha(rrce_cross_probe.__file__),
        parent_policy_hash=archive[args.parent]['policy_hash']))
    (out/'prompt.txt').write_text(prompt,encoding='utf-8')
    if not args.generate and args.reply is None:
        print(f'Preview: {out}; LLM calls=0')
        return 0
    if args.reply is not None:
        reply = args.reply.read_text(encoding='utf-8')
    else:
        from ..llm.runtime.config import load_from_env
        from ..llm.runtime.client_factory import build_langchain_chat_model
        from ..llm.operator_evolution.langchain_provider import LangChainOperatorEvolutionProvider
        runtime = replace(load_from_env(),max_retries=0,temperature=None,max_output_tokens=cfg['max_output_tokens'])
        provider = LangChainOperatorEvolutionProvider(build_langchain_chat_model(runtime),raw_response_dir=out,requested_temperature=None)
        log = dict(status='started',model=runtime.model,prompt_hash=sha(out/'prompt.txt'))
        write(out/'request.json',log)
        started=perf_counter()
        try:
            drafts = provider.revise_operator_candidates(prompt,{},n=1,operator_type='structural_scores',round_id=1)
            log.update(status='success' if drafts else 'parse_failure',metadata=provider.last_call_metadata)
        except Exception as exc:
            log.update(status='provider_failure',error_type=type(exc).__name__)
            raise
        finally:
            log['seconds']=perf_counter()-started
            write(out/'request.json',log)
        if not drafts:
            raise ValueError('No parsed score function; inspect raw response')
        reply=drafts[0].code
    (out/'reply.py').write_text(reply,encoding='utf-8')
    merged=splice(parent,reply,args.role,validate_score_source)
    (out/'policy.py').write_text(merged,encoding='utf-8')
    source=out/'candidate.py'
    source.write_text(assemble_score_source(merged),encoding='utf-8')
    write(out/'lineage.json',dict(parent=args.parent,refined_role=args.role,
        fixed_role='repair' if args.role=='destroy' else 'destroy',
        parent_policy_hash=archive[args.parent]['policy_hash'],reply_hash=sha(out/'reply.py'),
        policy_hash=sha(out/'policy.py'),candidate_hash=sha(source)))
    return replay(out,source,manifest,cfg,panel,rows,args.parent,args.role,instance)


def replay(out,source,manifest,cfg,panel,rows,parent,role,instance):
    from ..core.models import MultiRobotSolution
    from ..heuristics.alns_solver import ALNSConfig
    from ..heuristics.population_alns import PopulationPairSolver
    from ..heuristics.structural_search import StructuralExecutor,StructuralKernel
    old={(r['instance_id'],r['state_id']):r for r in rows if r['destroy']==r['repair']==parent}
    entries={e['instance_id']:e for e in manifest['entries']}
    solvers={}
    comparisons=[]
    with StructuralExecutor(source,expected_hash=sha(source)) as policy, (out/'cells.jsonl').open('w',encoding='utf-8') as stream:
        for s in panel:
            key=(s['instance_id'],s['state_id'])
            if key[0] not in solvers:
                solvers[key[0]]=PopulationPairSolver(instance(entries[key[0]]),constructor=cfg['constructor'],
                    config=ALNSConfig.enhanced(iterations=1,max_runtime_seconds=None,random_seed=s['seed'],
                        priced_local_search=True,segment_length=10,destroy_fraction=manifest['destroy_fraction'],capture_operator_states=False),
                    population_size=cfg.get('population_size',10),diversity_weight=cfg.get('diversity_weight',.15),
                    quality_gap=cfg.get('quality_gap',.12),acceptance_mode=cfg.get('population_acceptance','all'))
            solver=solvers[key[0]]
            parent_sol=MultiRobotSolution(routes=s['routes'])
            if not math.isclose(solver.solution_evaluator.evaluate(parent_sol).makespan,s['makespan'],rel_tol=1e-9):
                raise ValueError(f'Frozen parent makespan drift: {key}')
            row=probe_state(solver,parent_sol,{'child':policy},StructuralKernel,width=manifest['beam_width'],
                            price_cap=manifest['price_cap'],seed=s['seed'])[0]
            base=old[key]
            if role=='repair' and 'removed' in row and any(row[k]!=base[k] for k in ('removed','partial_routes','partial_costs','destroy_prices')):
                raise ValueError(f'Frozen destroy changed its output: {key}')
            row.update(instance_id=key[0],state_id=key[1])
            stream.write(json.dumps(row,allow_nan=False)+'\n'); stream.flush()
            comparisons.append(dict(instance_id=key[0],state_id=key[1],valid=row['valid'],
                parent_gain=base['gain'],child_gain=row.get('gain'),
                delta_gain=row['gain']-base['gain'] if row['valid'] else None,
                same_output=row['valid'] and row['after_routes']==base['after_routes']))
            print(json.dumps(dict(stage='refine_probe',state=key[1],valid=row['valid'],after=row.get('after'))),flush=True)
    valid=[r for r in comparisons if r['valid']]
    by=defaultdict(list)
    for r in valid: by[r['instance_id']].append(r['delta_gain'])
    complete=len(valid)==len(comparisons) and bool(valid)
    write(out/'summary.json',dict(status='complete' if complete else 'incomplete',
        candidate_hash=sha(source),policy_hash=sha(out/'policy.py'),states=comparisons,
        valid_states=len(valid),total_states=len(comparisons),
        mean_delta_gain=mean(mean(v) for v in by.values()) if complete else None,
        better=sum(r['delta_gain']>EPS for r in valid),worse=sum(r['delta_gain']<-EPS for r in valid),
        identical_outputs=sum(r['same_output'] for r in valid),scope='local probe only; not Racing fitness'))
    return 0 if complete else 2


if __name__=='__main__':
    raise SystemExit(main())
