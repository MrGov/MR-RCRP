import pytest

from mrta_rect_coverage.experiments.rrce_refine import feedback, functions, prompt_for, splice
from mrta_rect_coverage.llm.operator_evolution.structural_policy import (
    validate_score_source, assemble_score_source,
)

D = 'def score_destroy_candidate(candidate, context):\n    # preserve this comment\n    return candidate["released"]\n'
R = 'def score_repair_option(option, branch_context, global_context):\n    return -option["makespan"]\n'
PARENT = D + '\n' + R


def test_role_splice_preserves_other_function():
    reply = R.replace('"makespan"','"total"')
    child = splice(PARENT, reply, 'repair', validate_score_source)
    assert functions(child)['score_destroy_candidate'] == functions(PARENT)['score_destroy_candidate']
    assert functions(child)['score_repair_option'] == functions(reply)['score_repair_option']
    compile(assemble_score_source(child), '<assembled>', 'exec')
    child = splice(PARENT, D.replace('"released"','"total"'), 'destroy', validate_score_source)
    assert functions(child)['score_repair_option'] == functions(PARENT)['score_repair_option']


@pytest.mark.parametrize('reply', [PARENT, D, R+'\nx = 3\n', R.replace('return -option["makespan"]','return locals()'),
    R.replace('return -option["makespan"]','return score_destroy_candidate(option, branch_context)'),
    R.replace('global_context','other')])
def test_reject_unexpected_or_unsafe_reply(reply):
    with pytest.raises(ValueError):
        splice(PARENT,reply,'repair',validate_score_source)


def panel():
    rows=[]
    for state, mat in [('s1',[[.2,.1],[.12,.25]]),('s2',[[.05,.2],[.1,.1]])]:
        for i,d in enumerate('ab'):
            for j,r in enumerate('ab'):
                rows.append(dict(instance_id='I',state_id=state,destroy=d,repair=r,
                    valid=True,before=100,before_costs=[100,90],removed=[i+1],removed_by_robot=[1,0],
                    partial_routes=[[2],[3,4]],partial_costs=[70,90],released_by_robot=[30,0],after=100*(1-mat[i][j]),
                    after_costs=[100*(1-mat[i][j]),50],after_routes=[[i+1],[j+3]],
                    moved_tasks=[],migration_rate=0.,changed_state_tasks=[],gain=mat[i][j]))
    return rows


def test_feedback_conditioning_and_examples():
    rows=panel()
    f=feedback(rows,['a','b'],'a','repair')
    assert f['alternative']=='b'
    assert f['alternatives'][0]['better']==1 and f['alternatives'][0]['worse']==1
    assert all(c['native']['destroy']==c['alternative']['destroy']=='a' for c in f['examples'])
    assert f['destroy_diversity'][0]['mean_jaccard_distance']==1
    assert f['repair_similarity'][0]['comparisons']==4
    assert 'The runtime repair interface does NOT contain original ownership' in prompt_for(PARENT,R,f)
    f=feedback(rows,['a','b'],'a','destroy')
    assert all(c['native']['repair']==c['alternative']['repair']=='a' for c in f['examples'])


def test_incomplete_panel_rejected():
    with pytest.raises(ValueError,match='complete'):
        feedback(panel()[:-1],['a','b'],'a','repair')


def test_cli_preview_and_offline_reply(tmp_path,monkeypatch):
    import json
    import sys
    from types import SimpleNamespace
    from mrta_rect_coverage.experiments import rrce_refine as ref
    run=tmp_path/'run'; probe=tmp_path/'probe'
    run.mkdir(); probe.mkdir(); (run/'development').mkdir()
    ref.write(run/'config.json',dict(population_size=10,seconds_per_task=1,beam_width=3,price_cap=80000))
    ref.write(run/'entries.json',{}); ref.write(run/'development'/'manual.json',{})
    archive={}; artifacts={}
    for name in 'ab':
        p=run/f'{name}_policy.py'; p.write_text(PARENT,encoding='utf-8')
        c=run/f'{name}_candidate.py'; c.write_text(assemble_score_source(PARENT),encoding='utf-8')
        archive[name]=dict(origin='llm',valid=True,evaluation_status='fully_evaluated',
            source=str(c),hash=ref.sha(c),policy_source=str(p),policy_hash=ref.sha(p))
        artifacts[name]=archive[name]
    ref.write(run/'archive.json',archive)
    rows=panel()
    for r in rows: r['destroy_prices']=3
    (probe/'cells.jsonl').write_text('\n'.join(json.dumps(r) for r in rows),encoding='utf-8')
    ref.write(probe/'states.json',[dict(instance_id='I',state_id=s,makespan=100,routes=[[1,2],[3,4]]) for s in ('s1','s2')])
    ref.write(probe/'manifest.json',dict(protocol='rrce_cross_probe_v1',source_run=str(run),
        source_drift=[],source_hashes={},script_hash=ref.sha(ref.rrce_cross_probe.__file__),
        pairs=list('ab'),artifacts=artifacts,config_hash=ref.sha(run/'config.json'),
        entries_hash=ref.sha(run/'entries.json'),manual_hash=ref.sha(run/'development'/'manual.json')))
    monkeypatch.setitem(sys.modules,'mrta_rect_coverage.experiments.structural_evolution_v3',
        SimpleNamespace(ROOT=tmp_path,SOURCE_FILES=(),instance=None))
    args=['--probe-dir',str(probe),'--parent','a','--role','repair']
    assert ref.main(args+['--output-dir','preview'])==0
    assert (tmp_path/'preview'/'prompt.txt').is_file() and not (tmp_path/'preview'/'candidate.py').exists()
    reply=tmp_path/'reply.py'; reply.write_text(R,encoding='utf-8')
    monkeypatch.setattr(ref,'replay',lambda out,source,*args: 0 if source.is_file() else 1)
    assert ref.main(args+['--output-dir','child','--reply',str(reply)])==0
    assert ref.read(tmp_path/'child'/'lineage.json')['fixed_role']=='destroy'
    with pytest.raises(ValueError,match='new output directory'):
        ref.main(args+['--output-dir','child'])
