"""Real MRTA backend for evolve.py. Reuses the existing Direct execution path.

Fixed-state probes are un-timed in stopping criterion; timed full solves use
exactly the previous Population LNS budget and equal-initial-weight roulette.
No source edits, no LLM inside either evaluator.
"""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict
import json
import math
from pathlib import Path
from time import perf_counter
import traceback

from ...llm.operator_evolution.compatibility_graph import PairEvaluation, build_graph
from ...llm.operator_evolution.operator_population import file_hash
from .evolve import BUDGET, INSTANCE_IDS, SEED, STATES_PER_PANEL, pair_for, panel_gain, save
from .bootstrap import read_json


class EvolutionRuntime:
    def __init__(self, root, output):
        self.root, self.output = Path(root), Path(output)
        from . import portfolio
        if portfolio.PROTOCOL != 'rrce_direct_dr_portfolio_v1_1':
            raise RuntimeError('Install Portfolio v1.1 before running evolution')
        self.p=portfolio
        self.config=dict(seed=SEED,search_budget_seconds_per_condition=BUDGET,
                         population_size=10,destroy_fraction=.2,max_ls_iterations=20,
                         priced_local_search=True,population_acceptance='all',
                         diversity_weight=.15,quality_gap=.12,candidate_timeout_ms=1500.0)
        data=self.root/'data/structural_benchmark_v1'
        entries={e['instance_id']:e for e in read_json(data/'manifest.json')['entries']}
        batch=read_json(self.output/'evidence/batch/manifest.json')
        historical={e['instance_id']:e['sha256'] for e in batch['instances']}
        self.instances={}
        self.instance_hashes={}
        for iid in INSTANCE_IDS:
            e=entries[iid]; path=data/e['path']; digest=file_hash(path)
            if e['split']!='development' or digest!=e['sha256'] or digest!=historical[iid]:
                raise ValueError(f'Instance identity mismatch: {iid}')
            instance=portfolio.load_instance(path)
            if (instance.robot_count,instance.task_count)!=(2,20):
                raise ValueError(f'Unexpected size: {iid}')
            self.instances[iid]=instance;self.instance_hashes[iid]=digest
        self.panels={}
        self.provider=None

    def make_panels(self, archive):
        """Freeze four distinct quality-stratified parents per instance.

        HV uses a subset of the ten archived parents. Other instances use the
        existing population constructor, never a held-out solution. Re-evaluate
        the full G0 rectangle on these exact panels before comparing G1.
        """
        from ..rrce_direct_cross import clone
        historical=read_json(self.output/'evidence/cross/states.json')
        for iid,instance in self.instances.items():
            solver=self.p._make_solver(self.config,instance)
            if iid==INSTANCE_IDS[0]:
                candidates=[(s['routes'],s['origin'],int(s['seed'])) for s in historical if s['instance_id']==iid]
            else:
                individuals,_=solver._initialize_population()
                candidates=[(i.solution.routes,'initial_population',SEED+k) for k,i in enumerate(individuals)]
            unique={}
            for routes,origin,seed in candidates:
                parent=clone(routes)
                if not solver._is_valid_full_solution(parent):
                    raise ValueError(f'Infeasible panel parent: {iid}')
                key=tuple(tuple(r) for r in parent.routes)
                if key not in unique:
                    unique[key]=dict(routes=[list(r) for r in parent.routes],origin=origin,seed=seed,
                                     makespan=solver.solution_evaluator.evaluate(parent).makespan)
            ordered=sorted(unique.values(),key=lambda s:(s['makespan'],s['routes']))
            if len(ordered)<STATES_PER_PANEL:
                raise ValueError(f'Not enough distinct initial parents: {iid}')
            indices=[round(j*(len(ordered)-1)/(STATES_PER_PANEL-1)) for j in range(STATES_PER_PANEL)]
            rows=[dict(ordered[k],state_id=f's{j+1:03d}',instance_id=iid) for j,k in enumerate(indices)]
            pid='g001/'+iid.split('/')[1]
            self.panels[pid]=rows
            dest=self.output/'panels'/f'{iid.split("/")[1]}.json'
            save(dest,rows)
            archive.add_panel(pid,iid,[r['state_id'] for r in rows],dict(instance_sha256=self.instance_hashes[iid],
                  state_file=dest.relative_to(self.output).as_posix(),state_sha256=file_hash(dest),remove_count=4,
                  ls_max_iterations=20,rng='reset per D and R with state seed; child RNG as current wrapper',
                  selection='four distinct quality-stratified states',source='archived HV or current initialization'))
        return list(self.panels)

    def static_error(self, record, output):
        from ...llm.operator_evolution.candidate_security import code_sha256, validate_candidate_source
        try:
            path=output/record.source_path
            source=path.read_text(encoding='utf-8')
            if code_sha256(source)!=record.source_sha256:
                raise RuntimeError('Host source hash method differs from archived identity')
            compile(source,str(path),'exec')
            validate_candidate_source(source,record.role)
        except (SyntaxError,ValueError) as exc:
            return f'{type(exc).__name__}: {exc}'
        # Unexpected host exceptions should not be called a bad heuristic.
        return None

    def generate(self,pop,archive,panels,job,feedback,call):
        """Invoke the existing real provider once; retain raw response and prompt."""
        from ..direct_dr_evolution_v1 import _provider, _parse_direct_raw_response
        from ...llm.prompts.direct_dr import build_direct_destroy_prompt, build_direct_repair_prompt
        parent=pop.source_file(self.output,job.parent).read_text(encoding='utf-8')
        anchor=pop.records[job.anchor]
        anchor_source=pop.source_file(self.output,job.anchor).read_text(encoding='utf-8')
        if anchor.origin=='manual':
            from .bootstrap import native_method
            anchor_source=native_method(anchor_source,anchor.entrypoint)
        if job.role=='destroy':
            prompt=build_direct_destroy_prompt(round_id=1,seed_source=parent,mode='seeded',n=1)
            prompt+='\nFixed Repair partner (native method for reference; do not implement it):\n'+anchor_source
        else:
            prompt=build_direct_repair_prompt(round_id=1,seed_source=parent,destroy_source=anchor_source,mode='seeded',n=1)
        pair=pair_for(job.role,job.parent,job.anchor)
        baseline={pid:{'parent_pair_post_gain_pct':panel_gain(archive,pid,pair),
                       'manual_post_gain_pct':panel_gain(archive,pid,('D0','R0'))} for pid in panels}
        historic=[{k:r.get(k) for k in ('instance_id','condition','makespan','gap_to_manual_pct')}
                  for r in archive.solves.values() if r['run_id']=='portfolio_development_001' and len(r['pairs'])==1]
        prompt+='\n\n[Execution-guided refinement, generation 1]\n'
        prompt+='Fixed partner: '+job.anchor+'. Refine only '+job.role+' '+job.parent+'. The starting implementation is a generated parent, not necessarily manual.\n'
        prompt+='Observed code-review feedback (hypotheses to address): '+job.feedback+'\n'
        prompt+='Matched current local observations (percentage gains, not full-solve fitness): '+json.dumps(baseline)+'\n'
        prompt+='Historical fixed-pair development results (context only, not timing-matched to this run): '+json.dumps(historic)+'\n'
        prompt+='Goal: minimize global makespan, avoid repeated identical moves, use only declared APIs, limit unnecessary repeated pricing, preserve retained task robot membership AND order, and use provided rng. Return one complete Python function program in the requested JSON format. Do not modify the other role or host.\n'
        if feedback:
            prompt+='\n[Previous attempt failed; correct the actual execution/format defect]\n'+feedback
        folder=self.output/'prompts';folder.mkdir(exist_ok=True)
        prompt_path=folder/f'call_{call:03d}_{job.role}.txt';prompt_path.write_text(prompt,encoding='utf-8')
        raw_dir=self.output/'raw_responses';raw_dir.mkdir(exist_ok=True)
        raw=raw_dir/f'generate_{job.role}_round_{call:03d}_raw.txt'
        common=dict(prompt=prompt_path.relative_to(self.output).as_posix(),raw_response=raw.relative_to(self.output).as_posix())
        common['provider_invoked']=False
        try:
            if self.provider is None:
                self.provider=_provider(self.output)
            common['provider_invoked']=True
            drafts=self.provider.generate_operator_candidates(prompt,1,job.role,call)
        except Exception as exc:
            # Provider/transport/config failures are not candidate-code failures.
            return dict(common,ok=False,status='provider_error',debuggable=False,error=f'{type(exc).__name__}: {exc}')
        meta=dict(getattr(self.provider,'last_call_metadata',{}))
        common['provider_metadata']=meta
        if not drafts:
            try:
                drafts=_parse_direct_raw_response(raw,job.role,call)
            except Exception as exc:
                excerpt=raw.read_text(encoding='utf-8')[:8000] if raw.is_file() else ''
                return dict(common,ok=False,status='unparsed_response',debuggable=raw.is_file(),
                            error=f'{type(exc).__name__}: {exc}\nRaw response excerpt:\n{excerpt}')
        if not drafts:
            return dict(common,ok=False,status='empty_response',debuggable=False,error='No draft')
        draft=drafts[0]
        return dict(common,ok=True,status='generated',code=draft.code,description=draft.description,
                    provenance=f'provider call {call}; {common["raw_response"]}',llm_name=draft.name)

    @staticmethod
    def _attributed_error(details, runtime_name):
        """Only clear contract/runtime code failures are repairable by LLM."""
        for event in details.get('fallback_events',[]):
            if event.get('operator_name')!=runtime_name:
                continue
            reason=str(event.get('reason',''))
            status=event.get('execution_status')
            if status in ('invalid_result','invalid_solution','validation_failed'):
                return reason or status
            if status=='runtime_error' and 'communication failed' not in reason.lower():
                return reason or status
        return None

    def probe(self,pop,archive,panels,pairs,label):
        """Apply one D once per state and reuse its exact partial across requested R."""
        from ..rrce_direct_cross import ProbeSolver, invoke, clone
        from ...heuristics.alns_solver import ALNSConfig
        from ...core.dp_evaluator import RouteDPEvaluator
        from ...core.solution_evaluator import MultiRobotSolutionEvaluator
        report=dict(candidate_error={},valid=0,failed=0)
        path=self.output/'probes'/f'{label}.jsonl';path.parent.mkdir(exist_ok=True)
        def attribute(details,oid,pid,state,inputs):
            message=self._attributed_error(details,pop.records[oid].runtime_name)
            if message and oid not in report['candidate_error']:
                report['candidate_error'][oid]=f'{pid}/{state["state_id"]}, seed={state["seed"]}: {message}\nInput: {inputs}'
        with path.open('x',encoding='utf-8') as log:
            for pid in panels:
                iid=archive.panels[pid]['instance_id'];instance=self.instances[iid]
                solver=ProbeSolver(instance,constructor='spatial_sort',config=ALNSConfig.enhanced(
                    iterations=1,random_seed=SEED,destroy_fraction=.2,priced_local_search=True,
                    local_search_max_iterations=20,segment_length=10),population_size=10,
                    diversity_weight=.15,quality_gap=.12,acceptance_mode='all')
                with ExitStack() as stack:
                    pop.attach_pairs(solver,pairs,self.output,stack,self.config['candidate_timeout_ms'])
                    for state in self.panels[pid]:
                        parent=clone(state['routes']); pe=solver.solution_evaluator.evaluate(parent)
                        if not math.isclose(pe.makespan,state['makespan'],rel_tol=1e-9,abs_tol=1e-9):
                            raise ValueError(f'Frozen parent cost changed: {pid}/{state["state_id"]}')
                        seed=state['seed']
                        for d in dict.fromkeys(d for d,r in pairs):
                            dn=pop.records[d].runtime_name
                            value,dd=invoke(solver,solver.destroy_ops[dn],(clone(parent.routes),pe,4),seed)
                            attribute(dd,d,pid,state,parent.routes);partial=removed=partial_eval=None
                            if dd['valid']:
                                try:
                                    partial,removed=value
                                    if (len(removed)!=4 or not solver._is_valid_destroy_partition(parent,partial,removed)
                                        or partial.routes!=[[t for t in route if t not in set(removed)] for route in parent.routes]):
                                        raise ValueError('Destroy partition/removal/retained-order contract failed')
                                    partial_eval=solver.solution_evaluator.evaluate_partial(partial)
                                    dd.update(removed_tasks=list(removed),partial_routes=[list(x) for x in partial.routes])
                                except Exception:
                                    dd.update(valid=False,error=traceback.format_exc())
                            for _,r in (p for p in pairs if p[0]==d):
                                row=dict(panel_id=pid,state_id=state['state_id'],seed=seed,destroy_id=d,repair_id=r,
                                         parent_makespan=pe.makespan,valid=False,destroy_record=dd,
                                         destroy_seconds=dd['seconds'])
                                rd={}
                                if not dd['valid']:
                                    row.update(error=dd.get('error') or 'Destroy fallback',failure_stage='destroy')
                                else:
                                    rn=pop.records[r].runtime_name
                                    repaired,rd=invoke(solver,solver.repair_ops[rn],(clone(partial.routes),list(removed),partial_eval),seed)
                                    row.update(repair_record=rd,repair_seconds=rd['seconds']);attribute(rd,r,pid,state,dict(partial=partial.routes,removed=removed))
                                    if not rd['valid']:
                                        row.update(error=rd.get('error') or 'Repair fallback',failure_stage='repair')
                                    else:
                                        try:
                                            if not solver._is_valid_full_solution(repaired) or [[t for t in route if t not in set(removed)] for route in repaired.routes]!=partial.routes:
                                                raise ValueError('Repair contract failed')
                                            before=solver.solution_evaluator.evaluate(repaired)
                                            row.update(makespan_pre_ls=before.makespan,routes_pre_ls=[list(x) for x in repaired.routes])
                                            solver.insertion_pricer.clear_cache();start=perf_counter()
                                            child,after=solver._run_local_search(clone(repaired.routes),max_iterations=20)
                                            row['ls_seconds']=perf_counter()-start
                                            if not solver._is_valid_full_solution(child):raise ValueError('Invalid LS result')
                                            # Independent uncached verification outside timed LS.
                                            evaluator=MultiRobotSolutionEvaluator(RouteDPEvaluator(solver.cost_matrix,solver.states_by_task,enable_cache=False),instance=instance)
                                            verified=evaluator.evaluate(child)
                                            if not math.isclose(verified.makespan,after.makespan,rel_tol=1e-9,abs_tol=1e-9):
                                                raise ValueError('LS objective mismatch')
                                            if after.makespan>before.makespan+1e-8:raise ValueError('LS worsened solution')
                                            row.update(valid=True,makespan_post_ls=after.makespan,routes_post_ls=[list(x) for x in child.routes])
                                        except Exception:
                                            row.update(error=traceback.format_exc(),failure_stage='evaluation_or_ls')
                                workers=[*dd.get('worker_calls',[]),*rd.get('worker_calls',[])]
                                row['worker_started']=any(w.get('process_started') for w in workers)
                                archive.add_cell(PairEvaluation(pid,state['state_id'],d,r,row['valid'],pe.makespan,
                                    row.get('makespan_pre_ls'),row.get('makespan_post_ls'),row.get('destroy_seconds'),
                                    row.get('repair_seconds'),row.get('ls_seconds'),row['worker_started'],row.get('error'),
                                    path.relative_to(self.output).as_posix()))
                                report['valid' if row['valid'] else 'failed']+=1
                                log.write(json.dumps(row,ensure_ascii=False,allow_nan=False)+'\n');log.flush()
        print(f'  {label}: {report["valid"]} valid / {report["failed"]} failed cells',flush=True)
        return report

    def solve(self,pop,pairs,label):
        """Same real timed solver, with dynamic registry rather than frozen four candidates."""
        from ...core.dp_evaluator import RouteDPEvaluator
        from ...core.solution_evaluator import MultiRobotSolutionEvaluator
        rows=[]
        for iid,instance in self.instances.items():
            t=perf_counter();solver=None
            row=dict(condition=label,instance_id=iid,instance_sha256=self.instance_hashes[iid],seed=SEED,
                     budget_seconds=BUDGET,valid=False,comparison_eligible=False,llm_requests=0)
            dest=self.output/'solves'/label/f'{iid.split("/")[1]}.json'
            try:
                with ExitStack() as stack:
                    solver=self.p._make_solver(self.config,instance)
                    names=pop.attach_pairs(solver,pairs,self.output,stack,self.config['candidate_timeout_ms'])
                    row['pairs']=[list(x) for x in names]
                    row['setup_seconds']=perf_counter()-t
                    result=solver.solve()
                    row.update(config=asdict(solver.config),makespan=result.best_evaluation.makespan,
                       best_routes=result.best_solution.routes,initial_makespan=result.initial_makespan,
                       initial_population_routes=solver.initial_population_routes,runtime_seconds=result.runtime_seconds,
                       termination_reason=result.termination_reason,iterations_completed=result.iterations_completed,
                       generations_completed=result.generations_completed,generations_attempted=result.generations_attempted,
                       incomplete_iterations=result.incomplete_iterations,incomplete_iteration_records=result.incomplete_iteration_records,
                       population_history=result.population_history,final_population_routes=result.final_population_routes,
                       population_initialization_seconds=result.population_initialization_seconds,
                       timing_breakdown_seconds=result.timing_breakdown_seconds,operator_time_stats=result.operator_time_stats,
                       generated_operator_execution=solver.generated_operator_execution,fallback_events=list(result.fallback_events),
                       pair_weights_history=solver.weight_history,pair_weights_final=dict(solver.pair_weights),
                       budget_overrun_seconds=max(0,result.runtime_seconds-BUDGET))
                    trace=list(result.iteration_history);row['pair_trace']=trace
                    if len(trace)!=len(solver.observed_children):raise ValueError('Observation length mismatch')
                    for h,obs in zip(trace,solver.observed_children):
                        if h['iteration']!=obs['iteration'] or h['selection_action']!=obs['selection_action']:
                            raise ValueError('Observation identity mismatch')
                        h.update({k:obs[k] for k in (*self.p.STAGES,'worker_calls')})
                    row['selected_pair_counts']=dict(Counter(h['selection_action'] for h in trace))
                    row['pair_stats']=self.p.summarize_pairs(names,trace,solver.deployment_stats)
                    row['unselected_pairs']=[k for k,v in row['pair_stats'].items() if not v['calls']]
                    evaluator=MultiRobotSolutionEvaluator(RouteDPEvaluator(solver.cost_matrix,solver.states_by_task,enable_cache=False),instance=instance)
                    verified=evaluator.evaluate(result.best_solution)
                    row.update(verified_makespan=verified.makespan,per_robot_costs=verified.per_robot_costs,
                               solution_valid=solver._is_valid_full_solution(result.best_solution),
                               exact_check=math.isfinite(verified.makespan) and math.isclose(verified.makespan,result.best_evaluation.makespan,rel_tol=1e-9,abs_tol=1e-9))
                    row['protocol_issues']=self.p.generation_protocol_issues(row)
                    row['valid']=not row['protocol_issues']
                    row['comparison_eligible']=row['valid'] and not row['unselected_pairs']
            except Exception:
                row.update(valid=False,comparison_eligible=False,error=traceback.format_exc())
                if solver is not None:row.setdefault('fallback_events',list(solver.fallback_events))
            row['end_to_end_seconds']=perf_counter()-t
            save(dest,row)
            # Archive only compact summary + evidence location. Full traces stay in solves/.
            compact={k:v for k,v in row.items() if k not in ('pair_trace','population_history','final_population_routes','pair_weights_history')}
            compact['evidence']=dest.relative_to(self.output).as_posix()
            rows.append(compact)
            print(f'  {label} | {iid}: eligible={row["comparison_eligible"]} makespan={row.get("makespan")}',flush=True)
        return rows
