"""Offline controller tests; no model calls or real time-budgeted solves."""
from pathlib import Path
from statistics import mean

from mrta_rect_coverage.experiments.rrce.evolve import (
    advance, decide_survival, edge_valid, provisional, store_draft, JOBS, read_json,
)
from mrta_rect_coverage.llm.operator_evolution.operator_population import (
    OperatorPopulation, OperatorRecord, file_hash, text_hash,
)
from mrta_rect_coverage.llm.operator_evolution.compatibility_graph import PairArchive, PairEvaluation


def fixture(tmp_path):
    pop=OperatorPopulation(5);archive=PairArchive()
    folder=tmp_path/'sources/generated';folder.mkdir(parents=True)
    for role,prefix in [('destroy','D'),('repair','R')]:
        for i in range(3):
            oid=f'{prefix}{i}';source=f'# {oid}\n';path=folder/f'{oid}.py';path.write_text(source,encoding='utf-8')
            pop.add(OperatorRecord(oid,role,'manual' if i==0 else 'seeded',0,oid,
                     path.relative_to(tmp_path).as_posix(),text_hash(source),file_hash(path),role,status='validated'))
        pop.set_active(role,[f'{prefix}{i}' for i in range(3)])
    panels=['g001/a','g001/b']
    for pid in panels:archive.add_panel(pid,pid,['s1','s2'])
    return pop,archive,panels


class MockRuntime:
    def __init__(self,fail_first=False,fail_all_d=False,fail_new_new=False,invalid_solve=False):
        self.calls=[];self.fail_first=fail_first;self.fail_all_d=fail_all_d
        self.fail_new_new=fail_new_new;self.invalid_solve=invalid_solve;self.solve_calls=[]

    def generate(self,pop,archive,panels,job,feedback,call):
        self.calls.append((job.role,feedback,call))
        if self.fail_all_d and job.role=='destroy':
            return dict(ok=False,status='provider_error',debuggable=False,error='mock API unavailable')
        return dict(ok=True,status='generated',code=f'# mock {job.role} {call}\n',description='mock only')

    def static_error(self,record,output):
        return None

    def probe(self,pop,archive,panels,pairs,label):
        errors={};n=0
        for pid in panels:
            for sid in archive.panels[pid]['state_ids']:
                for d,r in pairs:
                    valid=not (self.fail_first and d=='D3' or self.fail_new_new and d=='D3' and r=='R3')
                    if not valid:errors[d]='mock candidate contract failure'
                    gain=10+(3 if int(d[1:])>=3 else 0)+(2 if int(r[1:])>=3 else 0)
                    archive.add_cell(PairEvaluation(pid,sid,d,r,valid,100.,100.-gain if valid else None,
                                        99.-gain if valid else None,error=None if valid else 'mock failure'))
                    n+=1
        return dict(candidate_error=errors,planned=n)

    def solve(self,pop,pairs,label):
        self.solve_calls.append((label,list(pairs)))
        rows=[]
        for iid in ['g001/a','g001/b']:
            valid=not (self.invalid_solve and label.endswith('_child'))
            rows.append(dict(instance_id=iid,seed=23,condition=label,valid=valid,
                comparison_eligible=valid,initial_population_routes=[[[1],[2]]],
                makespan=90. if label.endswith('_parent') else 89.,runtime_seconds=20.,iterations_completed=200,
                protocol_issues=[] if valid else ['mock failure']))
        return rows


def test_full_controller_two_children_and_new_cross(tmp_path):
    p,a,panels=fixture(tmp_path);runtime=MockRuntime()
    result=advance(p,a,panels,tmp_path,runtime)
    assert result['provider_calls']==2 and result['retained_new_count']==2
    assert result['allowed_pairs']==[[d,r] for d in ['D0','D1','D2','D3'] for r in ['R0','R1','R2','R3']]
    assert result['new_cross_cells']==64 and result['new_valid_cross_cells']==64
    assert len(runtime.solve_calls)==5 and result['full_solve_count']==10
    restored=read_json(tmp_path/'generation_001.json')
    assert OperatorPopulation.from_dict(restored['population']).active==p.active
    assert len(PairArchive.from_dict(restored['pair_archive']).solves)==10
    assert p.records['D3'].conditioned_on==('R0',) and p.records['R3'].conditioned_on==('D2',)
    assert len([v for v in a.solves.values() if v['evaluation_type']=='portfolio'])==2


def test_failed_child_self_debug_is_new_id_and_bounded(tmp_path):
    p,a,panels=fixture(tmp_path);runtime=MockRuntime(fail_first=True)
    result=advance(p,a,panels,tmp_path,runtime)
    assert result['provider_calls']==3
    assert p.records['D3'].status=='rejected' and p.records['D4'].status=='validated'
    assert p.records['D4'].parent_ids==('D1','D3') and 'D3' not in p.active['destroy']
    assert 'Failed source:' in runtime.calls[1][1]
    assert not edge_valid(a,panels,('D3','R0'))
    assert ['D4','R3'] in result['allowed_pairs']


def test_provider_failure_does_not_stop_other_role(tmp_path):
    p,a,panels=fixture(tmp_path);runtime=MockRuntime(fail_all_d=True)
    result=advance(p,a,panels,tmp_path,runtime)
    assert result['provider_calls']==2 and result['retained_new_count']==1
    assert p.active['destroy']==['D0','D1','D2'] and 'R3' in p.active['repair']
    assert not result['decisions'][0]['retain']


def test_failed_new_new_edge_not_deployed(tmp_path):
    p,a,panels=fixture(tmp_path);runtime=MockRuntime(fail_new_new=True)
    result=advance(p,a,panels,tmp_path,runtime)
    assert result['excluded_edges']==[['D3','R3']]
    assert ['D3','R3'] not in result['allowed_pairs']
    assert len(result['allowed_pairs'])==15
    graph=read_json(tmp_path/'compatibility_graphs.json')[panels[0]]
    assert graph['complete_state_ids']==[]  # balanced graph must not impute missing edges


def test_invalid_full_solve_cannot_admit_child(tmp_path):
    p,a,panels=fixture(tmp_path);result=advance(p,a,panels,tmp_path,MockRuntime(invalid_solve=True))
    assert result['retained_new_count']==0
    assert p.records['D3'].status=='validated'  # probe-valid, not selected
    assert p.active['destroy']==['D0','D1','D2']
    assert len(result['allowed_pairs'])==9


def test_duplicate_source_keeps_new_rejected_identity(tmp_path):
    p,a,panels=fixture(tmp_path)
    source=p.source_file(tmp_path,'D1').read_text(encoding='utf-8')
    oid,dup=store_draft(p,tmp_path,JOBS[0],dict(code=source),0)
    assert dup=='D1' and p.records[oid].status=='rejected'
    assert p.records['D1'].status=='validated'


def test_survival_rejects_unmatched_initialization_and_large_gap():
    a=dict(instance_id='a',seed=23,comparison_eligible=True,initial_population_routes=[[[1],[2]]],makespan=100.)
    b=dict(a,makespan=103.)
    assert decide_survival([a],[b],{'R0':{'mean_delta_pp':1.}})['retain']
    assert not decide_survival([a],[dict(b,makespan=106.)],{'R0':{'mean_delta_pp':2.}})['retain']
    assert not decide_survival([a],[dict(b,initial_population_routes=[[[2],[1]]])],{})['retain']
    assert not decide_survival([a],[b],{})['retain']


def test_incumbent_failure_stops_before_model(tmp_path):
    import pytest
    p,a,panels=fixture(tmp_path)
    class BadIncumbent(MockRuntime):
        def probe(self,pop,archive,panels,pairs,label):
            return {'candidate_error':{},'planned':0}
    runtime=BadIncumbent()
    with pytest.raises(RuntimeError,match='Incumbent panel'):
        advance(p,a,panels,tmp_path,runtime)
    assert runtime.calls==[]


def test_snapshot_identity_and_plan_only(tmp_path):
    import pytest
    from mrta_rect_coverage.experiments.rrce.evolve import load_generation0, run, INSTANCE_IDS, save
    source=tmp_path/'gen0';source.mkdir()
    p,a,_=fixture(source)
    save(source/'generation_000.json',dict(schema_version=1,generation=0,population=p.to_dict(),pair_archive=a.to_dict()))
    save(source/'manifest.json',dict(protocol='rrce_generation0_bootstrap_v1',source_evidence_sha256={},development_instances=INSTANCE_IDS))
    assert load_generation0(source)[0].active==p.active
    out=tmp_path/'planned'
    assert run(source,out,live=False) is None and not out.exists()
    (source/p.records['D1'].source_path).write_text('changed',encoding='utf-8')
    with pytest.raises(ValueError,match='Archived source differs'):
        load_generation0(source)
