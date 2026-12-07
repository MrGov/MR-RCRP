from pathlib import Path
import inspect
import json
import textwrap
import pytest

from mrta_rect_coverage.llm.operator_evolution.operator_population import OperatorRecord, OperatorPopulation, file_hash, text_hash
from mrta_rect_coverage.llm.operator_evolution.compatibility_graph import PairArchive, PairEvaluation, build_graph
from mrta_rect_coverage.experiments.rrce.bootstrap import native_method


def population():
    p=OperatorPopulation(3)
    for role, ids in [('destroy',['D0','D1']),('repair',['R0','R1'])]:
        for i in ids:
            p.add(OperatorRecord(i,role,'manual' if i.endswith('0') else 'seeded',0,i,i+'.py','x','y',role,status='validated'))
        p.set_active(role,ids)
    return p


def test_immutable_identity_and_lineage():
    p=population()
    assert p.next_id('destroy')=='D2'
    with pytest.raises(ValueError):
        p.add(p.records['D1'])
    p.add(OperatorRecord('D2','destroy','mutation',1,'rrce_D2','D2.py','x','y','destroy',parent_ids=('D1',)))
    with pytest.raises(ValueError):
        p.set_active('destroy',['D0','D2'])
    p.mark_validated('D2',True)
    p.set_active('destroy',['D0','D2'])
    assert 'D1' in p.records
    assert OperatorPopulation.from_dict(json.loads(json.dumps(p.to_dict()))).to_dict()==p.to_dict()


def cell(panel,state,d,r,gain,valid=True):
    return PairEvaluation(panel,state,d,r,valid,100,100-gain if valid else None,100-gain if valid else None,
                          .001,.003,.01,False,None if valid else 'runtime_error')


def test_balanced_interaction_and_missing_cells():
    p=population();a=PairArchive();a.add_panel('p','inst',['s0','s1'])
    for (d,r),g in zip([('D0','R0'),('D0','R1'),('D1','R0'),('D1','R1')],[0,2,4,10]):
        a.add_cell(cell('p','s0',d,r,g))
    a.add_cell(cell('p','s1','D0','R0',50))
    a.add_cell(cell('p','s1','D0','R1',0,False))
    g=build_graph(p,a,'p');e={(x['destroy_id'],x['repair_id']):x for x in g['edges']}
    assert g['complete_state_ids']==['s0']
    assert e['D0','R0']['post_ls']['observed_mean_gain_pct']==25
    assert e['D0','R0']['post_ls']['balanced_mean_gain_pct']==0
    assert e['D0','R0']['post_ls']['interaction_mean_pp']==1
    assert e['D0','R1']['post_ls']['interaction_mean_pp']==-1
    assert e['D0','R1']['failed']==1 and e['D1','R1']['missing']==1
    assert e['D1','R1']['post_ls']['interaction_mean_pp']==1
    with pytest.raises(ValueError):
        a.add_cell(cell('p','s0','D0','R0',0))
    b=PairArchive.from_dict(json.loads(json.dumps(a.to_dict())))
    assert build_graph(p,b,'p')==g


def test_portfolio_fitness_is_never_assigned_to_edges():
    p=population();a=PairArchive();a.add_panel('p','inst',['s0'])
    common=dict(run_id='batch',instance_id='inst',seed=23,valid=True,comparison_eligible=True,makespan=80)
    a.add_solve(dict(common,condition='fixed',pairs=[['D0','R0']]))
    a.add_solve(dict(common,condition='portfolio',pairs=[['D0','R0'],['D1','R1']]))
    g=build_graph(p,a,'p');e={(x['destroy_id'],x['repair_id']):x for x in g['edges']}
    assert len(e['D0','R0']['fixed_full_solve_records'])==1
    assert e['D1','R1']['fixed_full_solve_records']==[]
    assert e['D0','R0']['post_ls']['interaction_mean_pp'] is None
    assert not g['complete_state_ids']


def test_archived_source_tamper_detected(tmp_path):
    path=tmp_path/'D0.py';path.write_text('source',encoding='utf-8')
    p=OperatorPopulation();p.add(OperatorRecord('D0','destroy','seeded',0,'d','D0.py',text_hash('source'),file_hash(path),'destroy'))
    assert p.source_file(tmp_path,'D0')==path
    path.write_text('changed',encoding='utf-8')
    with pytest.raises(ValueError):
        p.source_file(tmp_path,'D0')


def test_native_method_extraction_preserves_actual_method_text():
    class ALNSSolver:
        def _d(self):
            return 42
    source=textwrap.dedent(inspect.getsource(ALNSSolver))
    assert native_method(source,'_d')==textwrap.dedent(inspect.getsource(ALNSSolver._d)).strip()
