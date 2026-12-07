"""Small offline tests of the unified controller; no API or timed solves."""
from itertools import product
from pathlib import Path
from types import SimpleNamespace, ModuleType
import hashlib
import json
import sys

from mrta_rect_coverage.llm.operator_evolution import evolution_engine as engine
from mrta_rect_coverage.llm.operator_evolution import operator_evaluator as evaluator
from mrta_rect_coverage.llm.operator_evolution.operator_population import OperatorPopulation


def test_fixed_iteration_rollout_and_failed_move(monkeypatch):
    def solution(routes):return SimpleNamespace(routes=[list(r) for r in routes])
    monkeypatch.setattr(evaluator,'clone',lambda s:solution(s.routes))
    calls=[]
    class Host:
        initial_solution=solution([[1,2],[3]])
        config=SimpleNamespace(destroy_fraction=.34)
        instance=SimpleNamespace(task_count=3)
        def __init__(self):
            self.fallback_events=[];self.generated_operator_execution={}
            self.solution_evaluator=SimpleNamespace(evaluate=lambda s:SimpleNamespace(makespan=10.+len(s.routes[0])),evaluate_partial=lambda s:None)
            self.destroy_ops={'d':self.destroy};self.repair_ops={'r':self.repair}
        def destroy(self,s,e,k):
            calls.append('D');return solution([[2],[3]]),[1]
        def repair(self,s,removed,e):
            calls.append('R');return solution([[1,2],[3]])
        def _initial_temperature(self,m):return 1.
        def _progress_temperature(self,t,elapsed,step):return 1.
        def _accept(self,a,b,t):return True,'tie'
        def _is_valid_full_solution(self,s):return sorted(sum(s.routes,[]))==[1,2,3]
        def _is_valid_destroy_partition(self,a,b,r):return sorted(sum(b.routes,[])+r)==[1,2,3]
    h=Host();row=evaluator.rollout(h,('d','r'),100)
    assert row['valid'] and row['iterations_completed']==100 and calls==['D','R']*100
    assert row['gain']==0 and len(row['best_history'])==101
    h=Host()
    # Omit the removed task to violate completeness.
    h.repair_ops['r']=lambda *a:solution([[2],[3]])
    row=evaluator.rollout(h,('d','r'),100)
    assert not row['valid'] and row['iterations_attempted']==1
    assert row['iterations_completed']==0 and row['gain'] is None


def test_compatibility_no_imputation_and_elite_coverage():
    ds=['D0','D1'];rs=['R0','R1']
    records={p:dict(valid=True,fitness=g) for p,g in zip(product(ds,rs),(.1,.2,.3,.6))}
    graph=evaluator.build_rollout_graph(ds,rs,records)
    assert graph['complete_rectangle'] and abs(graph['edges'][-1]['interaction']-.05)<1e-12
    records['D0','R1']=dict(valid=False,fitness=None)
    graph=evaluator.build_rollout_graph(ds,rs,records)
    assert not graph['complete_rectangle'] and all(e['interaction'] is None for e in graph['edges'])
    assert graph['edges'][1]['status']=='failed'
    selected=engine.select_portfolio(graph,4)
    assert ['D0','R1'] not in [e['pair'] for e in selected]
    assert {e['pair'][0] for e in selected}==set(ds) and {e['pair'][1] for e in selected}==set(rs)


class FakeEvaluator:
    def __init__(self,instances,config,output,population,stack):
        self.records={};self.workers={};self.calls=[]
    def evaluate(self,pair):
        pair=tuple(pair)
        if pair not in self.records:
            self.calls.append(pair)
            fitness=.1+.001*(int(pair[0][1:])+int(pair[1][1:]))
            self.records[pair]=dict(destroy_id=pair[0],repair_id=pair[1],valid=True,fitness=fitness,episodes=[dict(valid=True)],mean_seconds=.01,completed_moves=100)
        return self.records[pair]
    def ensure_rectangle(self,ds,rs):
        for p in product(ds,rs):self.evaluate(p)
    def graph(self,ds,rs):return evaluator.build_rollout_graph(ds,rs,self.records)
    def close_operator(self,oid):pass


def test_five_generation_fresh_discovery(tmp_path,monkeypatch):
    # Synthetic native source fixture + fake provider/evaluator. The real
    # controller, population, graph, selection, archives and export are used.
    host=tmp_path/'src/mrta_rect_coverage/heuristics/alns_solver.py';host.parent.mkdir(parents=True)
    host.write_text('class ALNSSolver:\n'+''.join(f'    def _{name}(self):\n        pass\n' for names in engine.NATIVE.values() for name in names),encoding='utf-8')
    output=tmp_path/'new_run';output.mkdir()
    security=ModuleType('mrta_rect_coverage.llm.operator_evolution.candidate_security')
    security.validate_candidate_source=lambda s,r:None
    security.code_sha256=lambda s:hashlib.sha256(s.encode()).hexdigest()
    monkeypatch.setitem(sys.modules,security.__name__,security)
    legacy=ModuleType('mrta_rect_coverage.experiments.direct_dr_evolution_v1')
    legacy._parse_direct_raw_response=lambda *a:[]
    monkeypatch.setitem(sys.modules,legacy.__name__,legacy)
    monkeypatch.setattr(engine.EvolutionEngine,'_prompt',lambda *a,**k:'fixture prompt')
    class Provider:
        calls=0
        last_call_metadata={}
        def generate_operator_candidates(self,prompt,n,role,round_id):
            self.calls+=1
            return [SimpleNamespace(code=f'# unique {role} {round_id}\n',description='fixture')]
    cfg=dict(operator_capacity_per_role=5,evolution_seed=23,max_self_debug_per_slot=1,upper_generations=5,upper_lns_iterations=100,portfolio_max_edges=10)
    provider=Provider();runner=engine.EvolutionEngine(tmp_path,output,cfg,{},provider,FakeEvaluator)
    lib=runner.discover()
    assert provider.calls==14 and len(lib['generations'])==6
    assert len(runner.evaluator.calls)==80 and len(set(runner.evaluator.calls))==80
    assert len(lib['population']['active']['destroy'])==len(lib['population']['active']['repair'])==5
    assert lib['generated_active_count']>0 and len(lib['portfolio'])<=10
    assert [g['action'] for g in lib['generations']]==['initialize','single_side_refine','homogeneous_crossover','reflective_redesign','joint_crossover','efficiency_diversity']
    assert lib['generated_deployed_count']<=lib['generated_active_count']
    assert len(list((output/'drafts').glob('*.py')))==14
    restored=OperatorPopulation.from_dict(json.loads((output/'library.json').read_text())['population'])
    for oid in restored.records:restored.source_file(output,oid)
    assert restored.active==runner.pop.active
    assert (output/'discovery_summary.json').is_file()


def test_solve_only_does_not_enter_discovery(tmp_path,monkeypatch):
    from mrta_rect_coverage.experiments.rrce import evolve
    cfg=dict(upper_generations=5,upper_lns_iterations=100,operator_capacity_per_role=5,
             portfolio_max_edges=10,lower_population_size=10,lower_ls_max_iterations=20,
             max_self_debug_per_slot=1,seeds=[23],evolution_seed=23,destroy_fraction=.2,
             candidate_timeout_ms=1500.,lower_search_budget_seconds=20.,development_instances=['case.txt'])
    config=tmp_path/'config.json';config.write_text(json.dumps(cfg))
    lib=tmp_path/'archive'/'library.json';lib.parent.mkdir();lib.write_text('{}')
    monkeypatch.setattr(evolve,'load_instances',lambda paths:({'case':object()},[]))
    def forbidden(*args,**kwargs):raise AssertionError('discovery entered from solve-only')
    monkeypatch.setattr(evolve,'discover',forbidden)
    seen=[]
    monkeypatch.setattr(evolve,'solve_library',lambda library,config,instances,output,baseline:seen.append(library))
    evolve.main(['--mode','solve','--library',str(lib),'--config',str(config),'--output',str(tmp_path/'solve')])
    assert seen==[lib]


def test_task_scaled_budget_and_fixed_override():
    from mrta_rect_coverage.experiments.rrce.evolve import lower_budget
    assert lower_budget(SimpleNamespace(task_count=20),{'lower_seconds_per_task':1.})==20.
    assert lower_budget(SimpleNamespace(task_count=60),{'lower_seconds_per_task':1.})==60.
    assert lower_budget(SimpleNamespace(task_count=60),{'lower_seconds_per_task':.5})==30.
    assert lower_budget(SimpleNamespace(task_count=60),{'lower_seconds_per_task':1.,'lower_search_budget_seconds':7.})==7.


def test_canonical_result_imports_and_no_class_redefinition():
    import pytest
    code='"""A draft."""\nfrom __future__ import annotations\ndef repair(partial_solution, unassigned_tasks, context, rng):\n    return RepairResult(solution=MultiRobotSolution(routes=[]))\n'
    assembled=engine.assemble_candidate_source(code,'repair')
    compile(assembled,'candidate.py','exec')
    assert 'from mrta_rect_coverage.llm.operator_evolution.protocols import RepairResult' in assembled
    assert 'from mrta_rect_coverage.core.models import MultiRobotSolution' in assembled
    assert assembled.endswith(code.split('\n',2)[2])
    assert engine.assemble_candidate_source(assembled,'repair')==assembled
    with pytest.raises(ValueError,match='redefine public type'):
        engine.assemble_candidate_source('def repair(partial_solution, unassigned_tasks, context, rng):\n    class RepairResult: pass\n    return RepairResult()','repair')
    with pytest.raises(ValueError,match='canonical import'):
        engine.assemble_candidate_source('from types import SimpleNamespace as RepairResult\n','repair')


def test_coverage_keeps_niches_and_penalizes_slow_edges():
    # Two equal-weight episodes, one fast broad pair, one specialist,
    # one slow near-duplicate and one failed pair. No forced node coverage.
    ds=['D0','D1','D2'];rs=['R0','R1']
    data={('D0','R0'):([.4,.3],1.),('D0','R1'):([.402,.301],8.),
          ('D1','R0'):([.1,.5],1.),('D1','R1'):([.1,.1],1.),
          ('D2','R0'):([.05,.05],1.)}
    records={p:dict(valid=True,fitness=sum(g)/2,mean_seconds=t,
                 episodes=[dict(gain=v,seconds=t) for v in g]) for p,(g,t) in data.items()}
    records['D2','R1']=dict(valid=False,fitness=None)
    g=evaluator.build_rollout_graph(ds,rs,records)
    result=engine.select_portfolio(g,3,cost_penalty=.005,min_edges=2)
    assert result[0]['pair']==['D0','R0']
    assert ['D1','R0'] in [e['pair'] for e in result]
    assert ['D2','R1'] not in [e['pair'] for e in result]
    assert len(result)<=3
    assert all(.5<=e['initial_weight']<=1.5 for e in result)
    selected=engine.select_survivors(g,2)
    assert len(selected['destroy'])==len(selected['repair'])==2
    assert all(any(e['status']=='valid' and e['destroy_id']==d and e['repair_id'] in selected['repair'] for e in g['edges']) for d in selected['destroy'])
