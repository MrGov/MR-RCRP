"""RRCE v1.4 unified entry: offline discovery and independent online MRTA solve.

Run from the project root: python -m mrta_rect_coverage.experiments.rrce.evolve
No historical outputs are required for a new discovery run.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import math
import shutil
from pathlib import Path
from time import perf_counter

from ...llm.operator_evolution.evolution_engine import EvolutionEngine, MANUAL_PAIR, save
from ...llm.operator_evolution.operator_population import OperatorPopulation, file_hash
from ...heuristics.rrce_destroy_intensity import DestroyIntensityPolicy

ROOT=Path(__file__).resolve().parents[4]
DEFAULT_CONFIG=ROOT/'configs/rrce_v1.json'


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def load_config(path):
    c=read_json(path)
    for k in ('upper_generations','upper_lns_iterations','operator_capacity_per_role','portfolio_max_edges','lower_population_size','lower_ls_max_iterations'):
        if type(c[k]) is not int or c[k]<1:raise ValueError(f'{k} must be a positive integer')
    if c['operator_capacity_per_role']<5:raise ValueError('Initial manual + generated slots require capacity >= 5')
    if not 1<=c.get('portfolio_min_edges',min(4,c['portfolio_max_edges']))<=c['portfolio_max_edges']:raise ValueError('Invalid portfolio edge bounds')
    if not math.isfinite(c.get('selection_cost_penalty',.005)) or c.get('selection_cost_penalty',.005)<0:raise ValueError('Invalid selection cost penalty')
    if type(c['max_self_debug_per_slot']) is not int or c['max_self_debug_per_slot'] not in (0,1):raise ValueError('Use zero or one Self-Debug attempt')
    if not c['seeds'] or any(type(s) is not int for s in c['seeds']) or len(set(c['seeds']))!=len(c['seeds']):raise ValueError('seeds must be distinct integers')
    if type(c['evolution_seed']) is not int:raise ValueError('evolution_seed must be an integer')
    if not 0<c['destroy_fraction']<=1 or any(not math.isfinite(c[k]) or c[k]<=0 for k in ('candidate_timeout_ms',)):raise ValueError('Invalid budget/fraction')
    for key in ('lower_seconds_per_task','lower_search_budget_seconds'):
        if key in c and (not math.isfinite(c[key]) or c[key]<=0):raise ValueError(f'Invalid {key}')
    if 'lower_seconds_per_task' not in c and 'lower_search_budget_seconds' not in c:raise ValueError('Specify a lower budget')
    if not c['development_instances'] or len(set(c['development_instances']))!=len(c['development_instances']):raise ValueError('Specify distinct development instances')
    DestroyIntensityPolicy.from_config(c)
    return c


def load_instances(paths):
    from ...core.instance_loader import load_instance
    instances={};metadata=[]
    for item in paths:
        path=Path(item)
        if not path.is_absolute():path=ROOT/path
        path=path.resolve()
        # IDs are full relative paths for the built-in benchmark, not basename.
        iid=path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)
        if iid in instances:raise ValueError('Duplicate instance: '+iid)
        instances[iid]=load_instance(path)
        metadata.append(dict(instance_id=iid,path=str(path),sha256=file_hash(path)))
    return instances,metadata


def discover(config, output, instances, *, resume=False):
    from ...llm.operator_evolution.provider_factory import build_provider
    from ...llm.operator_evolution.rrce_response import StrategyCodeProvider
    provider=StrategyCodeProvider(build_provider('langchain_openai_compatible',raw_response_dir=output/'raw_responses'))
    engine=EvolutionEngine(ROOT,output,config,instances,provider)
    return engine.discover(resume=resume)


def lower_budget(instance, config):
    # Legacy fixed-seconds configs and explicit CLI override remain supported.
    if 'lower_search_budget_seconds' in config:return float(config['lower_search_budget_seconds'])
    return float(config['lower_seconds_per_task'])*instance.task_count


def solve_one(instance, pop, library_root, portfolio, config, seed):
    """Existing generation-atomic Population LNS; no model provider is created."""
    from ...heuristics.alns_solver import ALNSConfig
    from ...heuristics.rrce_population_solver import RRCEPopulationSolver
    from ...core.dp_evaluator import RouteDPEvaluator
    from ...core.solution_evaluator import MultiRobotSolutionEvaluator
    t=perf_counter()
    budget=lower_budget(instance,config)
    cfg=ALNSConfig.enhanced(iterations=None,max_runtime_seconds=budget,
            random_seed=seed,destroy_fraction=config['destroy_fraction'],priced_local_search=True,
            local_search_max_iterations=config['lower_ls_max_iterations'],segment_length=10)
    solver=RRCEPopulationSolver(instance,constructor='spatial_sort',config=cfg,
            intensity_policy=DestroyIntensityPolicy.from_config(config),
            population_size=config['lower_population_size'],diversity_weight=.15,quality_gap=.12,acceptance_mode='all')
    pairs=[tuple(e['pair']) for e in portfolio]
    with ExitStack() as stack:
        names=pop.attach_pairs(solver,pairs,library_root,stack,config['candidate_timeout_ms'])
        priors={solver.key(name):float(edge['initial_weight']) for name,edge in zip(names,portfolio)}
        solver.pair_weights.update(priors)
        setup=perf_counter()-t
        result=solver.solve()
        # Same DP model, fresh noncached evaluation outside the search timer.
        evaluator=MultiRobotSolutionEvaluator(RouteDPEvaluator(solver.cost_matrix,solver.states_by_task,enable_cache=False),instance=instance)
        verified=evaluator.evaluate(result.best_solution)
        feasible=solver._is_valid_full_solution(result.best_solution) and math.isfinite(verified.makespan)
        exact=math.isclose(verified.makespan,result.best_evaluation.makespan,rel_tol=1e-9,abs_tol=1e-9)
        valid=(feasible and exact and not result.fallback_events and result.incomplete_iterations==0
               and result.termination_reason=='time' and result.generations_attempted==result.generations_completed
               and result.generations_completed>0 and result.runtime_seconds>=budget)
        row=dict(seed=seed,valid=valid,solution_feasible=feasible,exact_check=exact,
             makespan=verified.makespan,per_robot_costs=list(verified.per_robot_costs),best_routes=result.best_solution.routes,
             initial_makespan=result.initial_makespan,search_budget_seconds=budget,
             runtime_seconds=result.runtime_seconds,overshoot_seconds=max(0.,result.runtime_seconds-budget),
             setup_seconds=setup,population_initialization_seconds=result.population_initialization_seconds,
             termination_reason=result.termination_reason,iterations_completed=result.iterations_completed,
             generations_completed=result.generations_completed,generations_attempted=result.generations_attempted,
             incomplete_iterations=result.incomplete_iterations,fallback_events=result.fallback_events,
             timing_breakdown_seconds=result.timing_breakdown_seconds,generated_operator_execution=solver.generated_operator_execution,
             destroy_intensity_history=solver.intensity_history,
             portfolio=portfolio,runtime_pairs=names,pair_weights_initial=priors,pair_weights_final=dict(solver.pair_weights),
             pair_stats={key:{**{k:v for k,v in stat.items() if k!='accepted'},
                    'positive_reward_count':stat['accepted']} for key,stat in solver.deployment_stats.items()},history=result.iteration_history,population_history=result.population_history,
             llm_requests=0, fallback_count=len(result.fallback_events),
             generated_pair_calls=sum(solver.deployment_stats[solver.key(name)]['calls'] for pair,name in zip(pairs,names) if any(pop.records[oid].origin!='manual' for oid in pair)))
    row['end_to_end_seconds']=perf_counter()-t
    return row


def solve_library(library_path, config, instances, output, manual_baseline=False):
    lib=read_json(library_path)
    if lib.get('schema')!='rrce_operator_library_v1':raise ValueError('Expected RRCE v1 library.json')
    if lib.get('discovery_revision')!='rrce_v1_4':raise ValueError('Use the matching older solver for older libraries; v1.4 uses a different evaluation policy')
    if DestroyIntensityPolicy.from_config(lib['discovery_config']) != DestroyIntensityPolicy.from_config(config):
        raise ValueError('Lower destroy intensity must match the library discovery policy')
    root=Path(library_path).resolve().parent
    pop=OperatorPopulation.from_dict(lib['population'])
    conditions=[('rrce',lib['portfolio'])]
    if manual_baseline:
        manual_pop=OperatorPopulation.from_dict(lib['population'])
        manual_pop.set_active('destroy',['D0','D1','D2']);manual_pop.set_active('repair',['R0','R1','R2'])
        manual_pairs=[(d,r) for d in manual_pop.active['destroy'] for r in manual_pop.active['repair']]
        conditions=[('manual_fixed',[dict(pair=list(MANUAL_PAIR),initial_weight=1.)]),
                    ('manual_random_regret',[dict(pair=['D0','R1'],initial_weight=1.)]),
                    ('manual_portfolio',[dict(pair=list(p),initial_weight=1.) for p in manual_pairs]),*conditions]
    rows=[]
    for index,(iid,instance) in enumerate(instances.items()):
        for seed in config['seeds']:
            for label,portfolio in conditions:
                chosen=manual_pop if label.startswith('manual_') else pop
                row=solve_one(instance,chosen,root,portfolio,config,seed)
                row.update(instance_id=iid,condition=label)
                dest=output/'solves'/f'{index:03d}_{seed}_{label}.json';save(dest,row)
                compact={k:v for k,v in row.items() if k not in ('history','population_history','fallback_events','generated_operator_execution','pair_stats','portfolio','runtime_pairs','pair_weights_initial','pair_weights_final','best_routes','timing_breakdown_seconds','destroy_intensity_history')}
                compact['evidence']=dest.relative_to(output).as_posix();rows.append(compact)
                print(f'{label} | {iid} | seed={seed}: makespan={row["makespan"]}, valid={row["valid"]}',flush=True)
    baselines={(r['instance_id'],r['seed']):r for r in rows if r['condition']=='manual_fixed' and r['valid']}
    for row in rows:
        base=baselines.get((row['instance_id'],row['seed']))
        if base and row['valid']:row['gap_to_manual_pct']=100*(row['makespan']/base['makespan']-1)
    portfolio_baselines={(r['instance_id'],r['seed']):r for r in rows if r['condition']=='manual_portfolio' and r['valid']}
    for row in rows:
        base=portfolio_baselines.get((row['instance_id'],row['seed']))
        if base and row['valid']:row['gap_to_manual_portfolio_pct']=100*(row['makespan']/base['makespan']-1)
    summary=dict(library=str(library_path),library_sha256=file_hash(Path(library_path)),llm_requests=0,
                 rows=rows,valid_runs=sum(r['valid'] for r in rows),planned_runs=len(rows))
    save(output/'solve_summary.json',summary)
    return summary


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode',choices=('all','discover','solve'),default='all')
    parser.add_argument('--config',type=Path,default=DEFAULT_CONFIG)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--library',type=Path,help='Existing library.json for solve-only')
    parser.add_argument('--resume-from',type=Path,help='Recover a completed offline generation into a fresh output directory')
    parser.add_argument('--instance',action='append',help='Explicit online solve instance path (repeatable; solve-only)')
    parser.add_argument('--generations',type=int)
    parser.add_argument('--upper-iterations',type=int)
    parser.add_argument('--debug-single-instance',action='store_true')
    parser.add_argument('--lower-seconds',type=float)
    parser.add_argument('--manual-baseline',action='store_true',help='Run bottleneck-regret, random-regret, and nine-pair manual portfolio controls')
    args=parser.parse_args(argv)
    config=load_config(args.config)
    if args.mode!='solve':config['discovery_revision']='rrce_v1_4'
    if args.generations is not None:
        if args.generations<1:parser.error('--generations must be positive')
        config['upper_generations']=args.generations
    if args.upper_iterations is not None:
        if args.upper_iterations<1:parser.error('--upper-iterations must be positive')
        config['upper_lns_iterations']=args.upper_iterations
    if args.lower_seconds is not None:
        if not math.isfinite(args.lower_seconds) or args.lower_seconds<=0:parser.error('--lower-seconds must be positive')
        config['lower_search_budget_seconds']=args.lower_seconds
    if args.debug_single_instance:config['development_instances']=config['development_instances'][:1]
    if args.resume_from and args.mode=='solve':parser.error('--resume-from requires all or discover mode')
    if args.mode=='solve' and not args.library:parser.error('--mode solve requires --library')
    if args.mode!='solve' and (args.library or args.instance):parser.error('--library and --instance are solve-only options')
    output=(args.output or ROOT/'outputs'/('rrce_v1_4_solve_001' if args.mode=='solve' else 'rrce_v1_4_001')).resolve()
    if output.exists():raise FileExistsError(f'Choose a fresh --output directory: {output}')
    instances,metadata=load_instances(args.instance or config['development_instances'])
    if args.mode=='solve' and output.is_relative_to(args.library.resolve().parent):raise ValueError('Keep solve output separate from the offline library')
    if args.resume_from:
        source=args.resume_from.resolve()
        if output.is_relative_to(source):raise ValueError('Keep resume output separate from original run')
        prior=read_json(source/'run_config.json')
        if prior['config'].get('discovery_revision')!='rrce_v1_4':raise ValueError('Resume requires RRCE v1.4 discovery; use the matching older code for older runs')
        if prior['config']!=config:raise ValueError('Resume requires the original discovery configuration')
        if [(r['instance_id'],r['sha256']) for r in prior['instances']]!=[(r['instance_id'],r['sha256']) for r in metadata]:
            raise ValueError('Resume requires the original instance panel')
        snapshots=list(source.glob('generation_[0-9][0-9][0-9].json'))
        if not snapshots:raise ValueError('No completed generation to resume')
        if (source/'library.json').exists():raise ValueError('Discovery already finished; use --mode solve --library instead')
        for name in ('requests.json','rollout_archive.json','population_working.json'):
            if not (source/name).is_file():raise FileNotFoundError(source/name)
        requests=read_json(source/'requests.json')
        if not requests or requests[-1]['status']!='provider_error':
            raise ValueError('This recovery path is for recorded provider errors')
        shutil.copytree(source,output)
        shutil.copyfile(source/'run_config.json',output/'original_run_config.json')
    else:
        output.mkdir(parents=True)
    save(output/'run_config.json',dict(mode=args.mode,config=config,instances=metadata,
                                      resumed_from=str(args.resume_from.resolve()) if args.resume_from else None,
                                      source_hashes={p.relative_to(ROOT).as_posix():file_hash(p) for p in sorted((ROOT/'src/mrta_rect_coverage').rglob('*.py'))}))
    if args.mode!='solve':
        print(f"Offline discovery: {config['upper_generations']} generations; {config['upper_lns_iterations']} moves per pair/episode; {len(instances)} instances",flush=True)
        library=discover(config,output,instances,resume=bool(args.resume_from))
        print(f"Library: {output/'library.json'}; active generated={library['generated_active_count']}; calls={library['provider_calls']}",flush=True)
    if args.mode!='discover':
        solve_library(args.library if args.mode=='solve' else output/'library.json',config,instances,output,args.manual_baseline)
    print(f'RRCE finished: {output}',flush=True)


if __name__=='__main__':
    main()
