"""RRCE v1.5: unified discovery and RRCE / B2 / B2-1 benchmark.

All arms run one single-incumbent Pair-ALNS kernel and common initialization.
Default: discover once, reuse manual evaluations for B2, run all three arms.
Baseline mode never constructs an LLM provider. Solve mode loads a frozen library.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import csv
import json
import math
import shutil
from pathlib import Path
from statistics import mean, median
from time import perf_counter

from ...llm.operator_evolution.evolution_engine import (
    EvolutionEngine, save, initialize_manual, four_edge_portfolio,
    preset_manual_portfolio, MANUAL_DS, MANUAL_RS, PORTFOLIO_SIZE,
)
from ...llm.operator_evolution.operator_population import OperatorPopulation, file_hash
from ...llm.operator_evolution.operator_evaluator import PairEvaluator
from ...heuristics.rrce_destroy_intensity import DestroyIntensityPolicy
from ...heuristics.rrce_single_solver import RRCEPairSolver, make_config
from ...heuristics.rrce_initialization import (
    SCHEMA as INITIALIZATION_PROTOCOL, load_initializations,
    ensure_initialization, install_initialization,
)

ROOT = Path(__file__).resolve().parents[4]
DEFAULT_CONFIG = ROOT/'configs/rrce_v1.json'
REVISION = 'rrce_v1_5'
CONDITIONS = ('rrce','b2','b2-1')
PORTFOLIO_KEYS = {'rrce':'portfolio','b2':'b2_portfolio','b2-1':'b2_1_portfolio'}


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def validate_config(c):
    for key in ('upper_generations','upper_lns_iterations','operator_capacity_per_role',
                'portfolio_max_edges','portfolio_min_edges','lower_ls_max_iterations'):
        if type(c.get(key)) is not int or c[key]<1:
            raise ValueError(f'{key} must be a positive integer')
    if c['operator_capacity_per_role']<5:
        raise ValueError('Initial manual + generated slots require capacity >= 5')
    if c['portfolio_min_edges']!=PORTFOLIO_SIZE or c['portfolio_max_edges']!=PORTFOLIO_SIZE:
        raise ValueError('RRCE v1.5 benchmark requires exactly four edges in every arm')
    if not math.isfinite(c.get('selection_cost_penalty',.005)) or c.get('selection_cost_penalty',.005)<0:
        raise ValueError('Invalid selection cost penalty')
    if type(c['max_self_debug_per_slot']) is not int or c['max_self_debug_per_slot'] not in (0,1):
        raise ValueError('Use zero or one Self-Debug attempt')
    for name in ('seeds','lower_seeds'):
        if not c.get(name) or any(type(s) is not int for s in c[name]) or len(set(c[name]))!=len(c[name]):
            raise ValueError(f'{name} must contain distinct integer seeds')
    if type(c['evolution_seed']) is not int:
        raise ValueError('evolution_seed must be an integer')
    if not 0<c['destroy_fraction']<=1 or not math.isfinite(c['candidate_timeout_ms']) or c['candidate_timeout_ms']<=0:
        raise ValueError('Invalid destroy fraction or candidate timeout')
    for key in ('lower_seconds_per_task','lower_search_budget_seconds'):
        if key in c and (not math.isfinite(c[key]) or c[key]<=0):
            raise ValueError(f'Invalid {key}')
    if c.get('lower_iterations') is not None:
        if type(c['lower_iterations']) is not int or c['lower_iterations']<1:
            raise ValueError('lower_iterations must be positive')
    elif 'lower_seconds_per_task' not in c and 'lower_search_budget_seconds' not in c:
        raise ValueError('Specify a lower time or iteration budget')
    if not c['development_instances'] or len(set(c['development_instances']))!=len(c['development_instances']):
        raise ValueError('Specify distinct development instances')
    DestroyIntensityPolicy.from_config(c)
    return c


def load_config(path):
    c=read_json(path)
    if c.get('discovery_revision')!=REVISION:
        raise ValueError('Install the RRCE v1.5 config; do not reuse older fitness settings')
    return validate_config(c)


def load_instances(paths):
    from ...core.instance_loader import load_instance
    instances={}; metadata=[]
    for item in paths:
        path=Path(item)
        if not path.is_absolute(): path=ROOT/path
        path=path.resolve()
        iid=path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)
        if iid in instances: raise ValueError('Duplicate instance: '+iid)
        instances[iid]=load_instance(path)
        metadata.append(dict(instance_id=iid,path=str(path),sha256=file_hash(path)))
    return instances,metadata


def discover(config, output, instances, *, resume=False):
    from ...llm.operator_evolution.provider_factory import build_provider
    from ...llm.operator_evolution.rrce_response import StrategyCodeProvider
    provider=StrategyCodeProvider(build_provider('langchain_openai_compatible',
                                                  raw_response_dir=output/'raw_responses'))
    engine=EvolutionEngine(ROOT,output,config,instances,provider)
    return engine.discover(resume=resume)


def discover_baselines(config, output, development, conditions):
    """B2 = measured manual selection; B2-1 = four predeclared manual edges.

    No model/provider is created. If only B2-1 is requested, there is no pair
    evaluator, no offline rollout and no use of offline pair scores at all.
    """
    t=perf_counter()
    pop=initialize_manual(ROOT,output,config['operator_capacity_per_role'])
    manual_graph=None; b2=[]; measured_pairs=0; completed_moves=0
    if 'b2' in conditions:
        if not development: raise ValueError('B2 requires a development panel')
        with ExitStack() as stack:
            evaluator=PairEvaluator(development,config,output,pop,stack)
            evaluator.ensure_rectangle(MANUAL_DS,MANUAL_RS)
            manual_graph=evaluator.graph(MANUAL_DS,MANUAL_RS)
            measured_pairs=len(evaluator.records)
            completed_moves=sum(r['completed_moves'] for r in evaluator.records.values())
            save(output/'rollout_archive.json',list(evaluator.records.values()))
            b2=four_edge_portfolio(manual_graph,config.get('selection_cost_penalty',.005))
    lib=dict(schema='rrce_operator_library_v1',discovery_revision=REVISION,
             initialization_protocol=INITIALIZATION_PROTOCOL,
             population=pop.to_dict(),graph=None,portfolio=[],manual_graph=manual_graph,
             b2_portfolio=b2,b2_1_portfolio=preset_manual_portfolio(),
             available_conditions=['b2','b2-1'] if b2 else ['b2-1'],
             online_weight_initialization='equal_1.0',
             discovery_config=config,provider_calls=0,generated_active_count=0,
             generated_deployed_count=0,measured_pairs=measured_pairs,completed_moves=completed_moves,
             discovery_seconds=perf_counter()-t,
             evaluation_scope='B2: measured 3x3 manual development panel; B2-1: no offline evaluation' if b2
                              else 'B2-1 only: no offline pair evaluation')
    save(output/'library.json',lib)
    save(output/'discovery_summary.json',{k:v for k,v in lib.items() if k not in ('population','graph','manual_graph')})
    print(f"Manual library: {output/'library.json'}; measured pairs={measured_pairs}; LLM calls=0",flush=True)
    return lib


def lower_budget(instance, config):
    if config.get('lower_iterations') is not None:
        return dict(iterations=config['lower_iterations'],seconds=None)
    seconds=float(config['lower_search_budget_seconds']) if 'lower_search_budget_seconds' in config else float(config['lower_seconds_per_task'])*instance.task_count
    return dict(iterations=None,seconds=seconds)


def deployment_population(population, portfolio):
    """Evolutionary active membership and deployment membership are distinct."""
    pop=OperatorPopulation.from_dict(population)
    for index,role in enumerate(('destroy','repair')):
        pop.set_active(role,list(dict.fromkeys(e['pair'][index] for e in portfolio)))
    return pop


def solve_one(instance, pop, library_root, portfolio, config, seed, initialization):
    """One actual online solve, shared by every arm. Never invokes an LLM."""
    from ...core.dp_evaluator import RouteDPEvaluator
    from ...core.solution_evaluator import MultiRobotSolutionEvaluator
    from ...core.models import MultiRobotSolution
    t=perf_counter()
    budget=lower_budget(instance,config)
    cfg=make_config(config,seed,**budget)
    solver=RRCEPairSolver(instance,constructor='spatial_sort',config=cfg,
                         intensity_policy=DestroyIntensityPolicy.from_config(config))
    install_initialization(solver,initialization)
    pairs=[tuple(e['pair']) for e in portfolio]
    with ExitStack() as stack:
        names=pop.attach_pairs(solver,pairs,library_root,stack,config['candidate_timeout_ms'])
        priors={solver.key(name):1. for name in names}
        solver.pair_weights.update(priors)
        setup=perf_counter()-t
        row=solver.solve(capture_history=True)
        # Verify the retained best route in a fresh noncached DP evaluation.
        verification_started=perf_counter()
        best=MultiRobotSolution(routes=row['best_routes'])
        evaluator=MultiRobotSolutionEvaluator(RouteDPEvaluator(solver.cost_matrix,solver.states_by_task,
                                                              enable_cache=False),instance=instance)
        verified=evaluator.evaluate(best)
        feasible=solver._is_valid_full_solution(best) and math.isfinite(verified.makespan)
        exact=math.isclose(verified.makespan,row['best_feasible_makespan'],rel_tol=1e-9,abs_tol=1e-8)
        verification_seconds=perf_counter()-verification_started
        row.update(seed=seed,valid=bool(row['valid'] and feasible and exact),
                   solution_feasible=feasible,exact_check=exact,makespan=verified.makespan,
                   per_robot_costs=list(verified.per_robot_costs),
                   initial_constructor=initialization['selected_constructor'],
                   pre_initial_ls_makespan=initialization['pre_initial_ls_makespan'],
                   common_initialization_seconds=initialization['initialization_seconds'],
                   setup_seconds=setup,verification_seconds=verification_seconds,
                   standalone_online_seconds=initialization['initialization_seconds']+setup+row['runtime_seconds'],
                   search_budget_seconds=budget['seconds'],iteration_budget=budget['iterations'],
                   overshoot_seconds=max(0.,row['runtime_seconds']-budget['seconds']) if budget['seconds'] is not None else None,
                   portfolio=portfolio,runtime_pairs=names,pair_weights_initial=priors,
                   generated_operator_execution=row.pop('generated_execution'),
                   llm_requests=0,fallback_count=len(row['fallback_events']),
                   generated_pair_calls=sum(solver.deployment_stats[solver.key(name)]['calls'] for pair,name in zip(pairs,names)
                                      if any(pop.records[oid].origin!='manual' for oid in pair)))
    row['actual_run_seconds_excluding_shared_initialization']=perf_counter()-t
    return row


def compare_rows(rows, target, reference):
    refs={(r['instance_id'],r['seed']):r for r in rows if r['condition']==reference and r['valid']}
    gaps=[]; wins=ties=losses=0
    for row in rows:
        if row['condition']!=target or not row['valid']: continue
        base=refs.get((row['instance_id'],row['seed']))
        if base is None: continue
        delta=row['makespan']-base['makespan']
        gap=100*(row['makespan']/base['makespan']-1)
        gaps.append(gap);row['gap_to_'+reference.replace('-','_')+'_pct']=gap
        if math.isclose(row['makespan'],base['makespan'],rel_tol=1e-9,abs_tol=1e-8): ties+=1
        elif delta<0: wins+=1
        else: losses+=1
    return dict(target=target,reference=reference,matched_valid_runs=len(gaps),wins=wins,ties=ties,losses=losses,
                mean_gap_pct=mean(gaps) if gaps else None,median_gap_pct=median(gaps) if gaps else None)


def write_benchmark_summary(library_path,output,rows,conditions,planned):
    comparisons=[compare_rows(rows,a,b) for a,b in (('rrce','b2'),('rrce','b2-1'),('b2','b2-1'))
                 if a in conditions and b in conditions]
    summary=dict(library=str(library_path),library_sha256=file_hash(Path(library_path)),
                 conditions=list(conditions),llm_requests=0,rows=rows,
                 planned_runs=planned,completed_runs=len(rows),valid_runs=sum(r['valid'] for r in rows),
                 comparisons=comparisons,
                 budget_scope='search only; common initialization and setup separately reported',
                 budget_boundary='move_atomic',
                 interpretation='Development cases are not held-out evidence; invalid rows retained and excluded from matched ranking.')
    save(output/'solve_summary.json',summary)
    columns=('condition','instance_id','seed','valid','makespan','initial_makespan','best_pre_ls_makespan',
             'search_budget_seconds','iteration_budget','runtime_seconds','iterations_completed','time_to_best_seconds',
             'common_initialization_seconds','setup_seconds','standalone_online_seconds','generated_pair_calls',
             'fallback_count','gap_to_b2_pct','gap_to_b2_1_pct','evidence')
    tmp=output/'benchmark.csv.tmp'
    with tmp.open('w',newline='',encoding='utf-8-sig') as f:
        writer=csv.DictWriter(f,fieldnames=columns,extrasaction='ignore')
        writer.writeheader();writer.writerows(rows)
    tmp.replace(output/'benchmark.csv')
    return summary


def solve_library(library_path, config, instances, output, conditions=None):
    lib=read_json(library_path)
    if lib.get('schema')!='rrce_operator_library_v1' or lib.get('discovery_revision')!=REVISION:
        raise ValueError('Use a v1.5 library; older scores were measured under a different search kernel')
    if lib.get('initialization_protocol')!=INITIALIZATION_PROTOCOL:
        raise ValueError('Library has a different initialization protocol')
    original=lib['discovery_config']
    if (DestroyIntensityPolicy.from_config(original)!=DestroyIntensityPolicy.from_config(config)
            or original['lower_ls_max_iterations']!=config['lower_ls_max_iterations']):
        raise ValueError('Deployment LS and destroy-intensity rules must match discovery')
    available=lib['available_conditions']
    conditions=list(conditions or available)
    if not conditions or any(c not in available for c in conditions):
        raise ValueError(f'Requested arm missing from library. Available: {available}')
    root=Path(library_path).resolve().parent
    specs={}
    for label in conditions:
        portfolio=lib[PORTFOLIO_KEYS[label]]
        if len(portfolio)!=PORTFOLIO_SIZE or len({tuple(e['pair']) for e in portfolio})!=PORTFOLIO_SIZE:
            raise ValueError(f'{label} must have four distinct pairs')
        if label=='b2-1' and portfolio!=preset_manual_portfolio():
            raise ValueError('B2-1 must use the four predeclared pairs and no learned score')
        pop=deployment_population(lib['population'],portfolio)
        if label!='rrce' and any(pop.records[i].origin!='manual' for members in pop.active.values() for i in members):
            raise ValueError('Manual control contains a generated operator')
        specs[label]=(portfolio,pop)
    # In all mode, reuse the exact same initialization files produced by the
    # upper evaluator. In solve-only mode, create one fresh deterministic start
    # per instance using the same routine, without touching the offline library.
    cache=load_initializations(output,config)
    planned=len(instances)*len(config['lower_seeds'])*len(conditions)
    rows=[]
    for index,(iid,instance) in enumerate(instances.items()):
        initialization=ensure_initialization(iid,instance,config,output,cache)
        for seed in config['lower_seeds']:
            for label in conditions:
                portfolio,pop=specs[label]
                row=solve_one(instance,pop,root,portfolio,config,seed,initialization)
                row.update(instance_id=iid,condition=label)
                dest=output/'solves'/f'{index:03d}_{seed}_{label}.json'
                save(dest,row)
                omit={'history','best_history','pre_ls_best_history','fallback_events','generated_operator_execution',
                      'pair_stats','portfolio','runtime_pairs','pair_weights_initial','pair_weights_final','best_routes',
                      'initial_routes','timing_breakdown_seconds','destroy_intensity_history','requested_remove_counts','removed_counts'}
                compact={k:v for k,v in row.items() if k not in omit}
                compact['evidence']=dest.relative_to(output).as_posix();rows.append(compact)
                write_benchmark_summary(library_path,output,rows,conditions,planned)
                print(f'{label} | {iid} | seed={seed}: makespan={row["makespan"]}, moves={row["iterations_completed"]}, valid={row["valid"]}',flush=True)
    summary=write_benchmark_summary(library_path,output,rows,conditions,planned)
    for comparison in summary['comparisons']:
        print(f"{comparison['target']} vs {comparison['reference']}: {comparison['wins']}W/{comparison['ties']}T/{comparison['losses']}L; mean gap={comparison['mean_gap_pct']}%",flush=True)
    return summary


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode',choices=('all','discover','solve','baseline'),default='all')
    parser.add_argument('--config',type=Path,default=DEFAULT_CONFIG)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--library',type=Path,help='Frozen v1.5 library.json (solve mode)')
    parser.add_argument('--conditions',nargs='+',choices=CONDITIONS,help='Select online arms; baseline mode permits b2 and b2-1 only')
    parser.add_argument('--resume-from',type=Path,help='Recover a completed v1.5 generation into a fresh output directory')
    parser.add_argument('--instance',action='append',help='Explicit online instance path, repeatable; solve/baseline modes only')
    parser.add_argument('--generations',type=int)
    parser.add_argument('--upper-iterations',type=int)
    parser.add_argument('--debug-single-instance',action='store_true')
    budget=parser.add_mutually_exclusive_group()
    budget.add_argument('--lower-seconds',type=float)
    budget.add_argument('--lower-iterations',type=int,help='Optional fixed-move benchmark instead of nominal per-task time')
    parser.add_argument('--lower-seeds',type=int,nargs='+')
    parser.add_argument('--manual-baseline',action='store_true',help='Compatibility option; all three arms run by default')
    args=parser.parse_args(argv)
    config=load_config(args.config)
    if args.generations is not None: config['upper_generations']=args.generations
    if args.upper_iterations is not None: config['upper_lns_iterations']=args.upper_iterations
    if args.lower_seconds is not None:
        config.pop('lower_iterations',None);config['lower_search_budget_seconds']=args.lower_seconds
    if args.lower_iterations is not None: config['lower_iterations']=args.lower_iterations
    if args.lower_seeds is not None: config['lower_seeds']=args.lower_seeds
    if args.debug_single_instance: config['development_instances']=config['development_instances'][:1]
    validate_config(config)
    if args.resume_from and args.mode not in ('all','discover'):
        parser.error('--resume-from requires all or discover mode')
    if (args.mode=='solve')!=bool(args.library):
        parser.error('--library is required in solve mode and only permitted there')
    if args.mode not in ('solve','baseline') and args.instance:
        parser.error('--instance is for solve or baseline mode')
    conditions=args.conditions
    if conditions and len(set(conditions))!=len(conditions): parser.error('Duplicate conditions')
    if args.mode=='baseline':
        conditions=conditions or ['b2','b2-1']
        if 'rrce' in conditions: parser.error('Baseline mode never generates RRCE; choose b2 and/or b2-1')
    elif args.mode=='all':
        conditions=conditions or list(CONDITIONS)
    elif args.mode=='discover' and conditions:
        parser.error('--conditions applies to online solve, not discover-only mode')
    output=(args.output or ROOT/'outputs'/({'all':'rrce_v1_5_001','discover':'rrce_v1_5_discover_001',
                                           'solve':'rrce_v1_5_solve_001','baseline':'rrce_v1_5_baseline_001'}[args.mode])).resolve()
    if output.exists(): raise FileExistsError(f'Choose a fresh --output directory: {output}')
    if args.library and output.is_relative_to(args.library.resolve().parent):
        raise ValueError('Keep solve output separate from the offline library')
    development={};development_meta=[]
    if args.mode in ('all','discover') or (args.mode=='baseline' and 'b2' in conditions):
        development,development_meta=load_instances(config['development_instances'])
    if args.mode=='discover':
        instances,metadata={},[]
    elif args.instance:
        instances,metadata=load_instances(args.instance)
    elif development:
        instances,metadata=development,development_meta
    else:
        instances,metadata=load_instances(config['development_instances'])
    if args.resume_from:
        source=args.resume_from.resolve()
        if output.is_relative_to(source): raise ValueError('Keep resume output separate from original run')
        prior=read_json(source/'run_config.json')
        if prior['config'].get('discovery_revision')!=REVISION or prior['config']!=config:
            raise ValueError('Resume requires the original v1.5 discovery configuration')
        if [(r['instance_id'],r['sha256']) for r in prior['instances']]!=[(r['instance_id'],r['sha256']) for r in development_meta]:
            raise ValueError('Resume requires the original development instance panel')
        if not list(source.glob('generation_[0-9][0-9][0-9].json')):
            raise ValueError('No completed generation to resume')
        if (source/'library.json').exists(): raise ValueError('Discovery already finished; use --mode solve --library')
        for name in ('requests.json','rollout_archive.json','population_working.json','initial_solutions.json'):
            if not (source/name).is_file(): raise FileNotFoundError(source/name)
        requests=read_json(source/'requests.json')
        if not requests or requests[-1]['status']!='provider_error':
            raise ValueError('This recovery path is for recorded provider errors')
        shutil.copytree(source,output)
        shutil.copyfile(source/'run_config.json',output/'original_run_config.json')
    else:
        output.mkdir(parents=True)
    save(output/'run_config.json',dict(mode=args.mode,config=config,instances=development_meta or metadata,
         development_instances=development_meta,solve_instances=metadata,conditions=conditions,
         resumed_from=str(args.resume_from.resolve()) if args.resume_from else None,
         source_hashes={p.relative_to(ROOT).as_posix():file_hash(p) for p in sorted((ROOT/'src/mrta_rect_coverage').rglob('*.py'))}))
    if args.mode in ('all','discover'):
        print(f"Offline discovery: {config['upper_generations']} generations; {config['upper_lns_iterations']} full D/R/LS/SA moves per pair/episode; {len(development)} development instances",flush=True)
        library=discover(config,output,development,resume=bool(args.resume_from))
        print(f"Library: {output/'library.json'}; deployed generated={library['generated_deployed_count']}; calls={library['provider_calls']}",flush=True)
    elif args.mode=='baseline':
        discover_baselines(config,output,development,conditions)
    if args.mode!='discover':
        solve_library(args.library if args.mode=='solve' else output/'library.json',config,instances,output,conditions)
    print(f'RRCE v1.5 finished: {output}',flush=True)


if __name__=='__main__':
    main()
