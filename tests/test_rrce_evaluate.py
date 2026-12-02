import json
from types import SimpleNamespace
import sys

import pytest
from mrta_rect_coverage.experiments import rrce_evaluate as ev
from mrta_rect_coverage.experiments import rrce_cross_probe, rrce_refine

D = 'def score_destroy_candidate(candidate, context):\n    return candidate["released"] + {}\n'
R = 'def score_repair_option(option, branch_context, global_context):\n    return -option["makespan"] + {}\n'


@pytest.fixture
def cohort(tmp_path):
    root = tmp_path
    run, probe = root/'run', root/'probe'
    run.mkdir(); probe.mkdir(); (run/'development').mkdir()
    labels = ['r1_c1','r2_c4','r1_c4']
    cfg = dict(output_dir='run', seeds=[23], racing={'mode':'debug'})
    entries = {'development':[{'instance_id':'I'}]}
    ev.write(run/'config.json', cfg)
    ev.write(run/'entries.json', entries)
    ev.write(run/'development'/'manual.json', {})
    archive = {}; sources = {}
    for i,n in enumerate(labels):
        p,c = run/f'{n}_policy.py',run/f'{n}_candidate.py'
        sources[n]=D.format(i)+'\n'+R.format(i)
        p.write_text(sources[n],encoding='utf-8'); c.write_text(ev.assemble_score_source(sources[n]),encoding='utf-8')
        archive[n]=dict(valid=True,evaluation_status='fully_evaluated',policy_source=str(p),source=str(c),policy_hash=ev.sha(p),hash=ev.sha(c))
    ev.write(run/'archive.json',archive)
    ev.write(probe/'manifest.json',dict(protocol='rrce_cross_probe_v1',source_run=str(run),source_drift=[],source_hashes={},script_hash=ev.sha(rrce_cross_probe.__file__),pairs=labels,artifacts=archive,entries=entries['development'],config_hash=ev.sha(run/'config.json'),entries_hash=ev.sha(run/'entries.json'),manual_hash=ev.sha(run/'development'/'manual.json')))
    ev.write(probe/'states.json',[dict(instance_id='I',state_id='s1')])
    rows=[dict(instance_id='I',state_id='s1',destroy=d,repair=r,valid=True,gain=.1+i*.01+j*.001) for i,d in enumerate(labels) for j,r in enumerate(labels)]
    (probe/'cells.jsonl').write_text('\n'.join(map(json.dumps,rows)),encoding='utf-8')
    refinements={}
    for role,parent,reply in [('repair','r1_c4',R.format(9)),('destroy','r2_c4',D.format(9))]:
        f=root/role; f.mkdir(); refinements[role]=f
        ev.write(f/'manifest.json',dict(protocol='rrce_refine_v1',probe=str(probe),input_hashes={p:ev.sha(probe/p) for p in ('manifest.json','states.json','cells.jsonl')},source_hashes={},script_hash=ev.sha(rrce_refine.__file__),probe_script_hash=ev.sha(rrce_cross_probe.__file__),parent=parent,role=role,parent_policy_hash=archive[parent]['policy_hash']))
        merged=ev.splice(sources[parent],reply,role,ev.validate_score_source)
        for p,s in [('reply.py',reply),('policy.py',merged),('candidate.py',ev.assemble_score_source(merged))]: (f/p).write_text(s,encoding='utf-8')
        lineage=dict(parent=parent,refined_role=role,fixed_role='destroy' if role=='repair' else 'repair',parent_policy_hash=archive[parent]['policy_hash'],reply_hash=ev.sha(f/'reply.py'),policy_hash=ev.sha(f/'policy.py'),candidate_hash=ev.sha(f/'candidate.py'))
        ev.write(f/'lineage.json',lineage)
        g=next(x['gain'] for x in rows if x['destroy']==x['repair']==parent)
        ev.write(f/'summary.json',dict(status='complete',valid_states=1,total_states=1,states=[dict(instance_id='I',state_id='s1',valid=True,parent_gain=g,child_gain=g-.02)],policy_hash=lineage['policy_hash'],candidate_hash=lineage['candidate_hash']))
    return root,probe,refinements,sources


def test_cohort_preserves_roles_and_bad_local_child(cohort):
    root,probe,refs,old=cohort
    _,_,sources,records,_=ev.load_cohort(root,probe,refs,{})
    assert len(sources)==6
    assert ev.functions(sources['cross_d3_r2'])[ev.NAMES['destroy']]==ev.functions(old['r1_c4'])[ev.NAMES['destroy']]
    assert ev.functions(sources['cross_d3_r2'])[ev.NAMES['repair']]==ev.functions(old['r2_c4'])[ev.NAMES['repair']]
    assert records['refine_destroy']['local_gain'] < records['r2_c4']['local_gain']


def test_reject_changed_reply(cohort):
    root,probe,refs,_=cohort
    (refs['repair']/'reply.py').write_text(R.format(10),encoding='utf-8')
    with pytest.raises(ValueError,match='Reply hash'):
        ev.load_cohort(root,probe,refs,{})


def test_reject_incomplete_refinement(cohort):
    root,probe,refs,_=cohort
    path=refs['destroy']/'summary.json'; s=ev.read(path); s['status']='incomplete'; ev.write(path,s)
    with pytest.raises(ValueError,match='Incomplete refinement'):
        ev.load_cohort(root,probe,refs,{})


def test_cli_freezes_cohort_and_resumes(cohort,monkeypatch):
    root,probe,refs,_=cohort
    calls=[]
    class Study:
        def __init__(self,config,resume=False):
            self.out=root/ev.read(config)['output_dir']; self.entries={'development':[{'instance_id':'I'}]}
            self.ledger=[]; self.groups={}
            if resume:
                self.archive=ev.read(self.out/'archive.json')
            else:
                self.out.mkdir(); ev.write(self.out/'config.json',ev.read(config)); self.archive={}
        def seed(self): (self.out/'sources').mkdir()
        def persist(self): ev.write(self.out/'archive.json',self.archive)
        def _pairs_for_label(self,label): return [['manual_d','manual_r']]
        def evaluate(self,label,pairs):
            calls.append(label)
            return {'valid':True,'rows':[dict(instance_id='I',seed=23,makespan=100,solve_seconds=20,end_to_end_seconds=21)]}
        def race_round(self,r,names,inc):
            calls.append(tuple(names)); (self.out/'development').mkdir(exist_ok=True)
            for n in names:
                self.archive[n]['evaluation_status']='fully_evaluated'; self.groups[n]={'valid':True,'score':-.01}
                ev.write(self.out/'development'/f'{n}.json',{'rows':[dict(instance_id='I',seed=23,makespan=99,solve_seconds=20,end_to_end_seconds=21,iterations=15)]})
            self.persist(); return {'promoted':names}
        def survivors(self): return list(self.groups)
    monkeypatch.setitem(sys.modules,'mrta_rect_coverage.experiments.structural_evolution_v3',SimpleNamespace(ROOT=root,SOURCE_FILES=(),EvolutionV3=Study))
    args=['--probe-dir',str(probe),'--repair-dir',str(refs['repair']),'--destroy-dir',str(refs['destroy']),'--output-dir','out']
    assert ev.main(args)==0
    assert calls[0]=='manual' and len(calls[1])==6
    assert ev.read(root/'out'/'summary.json')['llm_calls']==0
    assert ev.main(args+['--resume'])==0
    config=root/'out'/'config.json'; original=ev.read(config)
    ev.write(config,{**original,'seeds':[42]})
    with pytest.raises(ValueError,match='Resume manifest mismatch'):
        ev.main(args+['--resume'])
    ev.write(config,original)
    p=root/'out'/'sources'/'refine_destroy'/'policy.py'; p.write_text('bad',encoding='utf-8')
    with pytest.raises(ValueError,match='hash mismatch'):
        ev.main(args+['--resume'])
