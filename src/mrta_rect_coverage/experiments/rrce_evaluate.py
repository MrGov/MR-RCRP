"""Phase 2.3: compare frozen parents, direct recombination and role refinements.

Use V3's real SinglePair racing/evaluation, without LLM calls or pool selection.
"""
from __future__ import annotations

import argparse
import json
import math
from statistics import mean
from pathlib import Path
from tempfile import TemporaryDirectory

from . import rrce_cross_probe, rrce_refine
from .rrce_cross_probe import read, sha, write
from .rrce_refine import functions, splice, NAMES
from ..llm.operator_evolution.structural_policy import validate_score_source, assemble_score_source


def checked_source(policy, candidate, policy_hash, candidate_hash):
    if sha(policy) != policy_hash or sha(candidate) != candidate_hash:
        raise ValueError(f'Source hash mismatch: {policy}')
    source = policy.read_text(encoding='utf-8')
    validate_score_source(source)
    if candidate.read_text(encoding='utf-8') != assemble_score_source(source):
        raise ValueError(f'Assembled source mismatch: {candidate}')
    return source


def load_cohort(root, probe, refinements, current):
    """Check provenance and build exactly the six planned candidates, in memory."""
    manifest = read(probe/'manifest.json')
    if (manifest['protocol'] != 'rrce_cross_probe_v1' or manifest['source_drift']
            or manifest['source_hashes'] != current
            or manifest['script_hash'] != sha(rrce_cross_probe.__file__)):
        raise ValueError('Phase 1 protocol or host source drift')
    run = Path(manifest['source_run']).resolve()
    for file, key in [('config.json','config_hash'), ('entries.json','entries_hash'),
                      ('development/manual.json','manual_hash')]:
        if sha(run/file) != manifest[key]:
            raise ValueError(f'Historical input drift: {file}')
    cfg = read(run/'config.json')
    archive = read(run/'archive.json')
    labels = ['r1_c1','r2_c4','r1_c4']
    if manifest['pairs'] != labels:
        raise ValueError('Expected the three Phase 1 pairs in their original order')
    if read(run/'entries.json')['development'] != manifest['entries']:
        raise ValueError('Development panel drift')
    panel = read(probe/'states.json')
    keys = {(s['instance_id'],s['state_id']) for s in panel}
    if not keys or len(keys) != len(panel):
        raise ValueError('Invalid state panel')
    rows = [json.loads(line) for line in (probe/'cells.jsonl').read_text(encoding='utf-8').splitlines()]
    expected = {(i,s,d,r) for i,s in keys for d in labels for r in labels}
    if (len(rows) != len(expected) or {(r['instance_id'],r['state_id'],r['destroy'],r['repair'])
            for r in rows} != expected or not all(r['valid'] for r in rows)):
        raise ValueError('Incomplete Phase 1 matrix')
    summary = rrce_cross_probe.summarize(rows, labels)
    gains = summary['mean_gain']
    sources, records = {}, {}
    inputs = {'probe': {f:sha(probe/f) for f in ('manifest.json','states.json','cells.jsonl')}}
    for i, name in enumerate(labels):
        a = archive[name]
        art = manifest['artifacts'][name]
        if (not a['valid'] or a['evaluation_status'] != 'fully_evaluated'
                or a['policy_hash'] != art['policy_hash'] or a['hash'] != art['hash']):
            raise ValueError(f'Invalid archived parent: {name}')
        policy, candidate = ((root/Path(a[k].replace('\\','/'))).resolve()
                             for k in ('policy_source','source'))
        if not all(p.is_relative_to(run) for p in (policy,candidate)):
            raise ValueError(f'Archived source outside original run: {name}')
        sources[name] = checked_source(policy,candidate,a['policy_hash'],a['hash'])
        records[name] = dict(operation='historical_parent', parents=[],
                             destroy=name, repair=name, local_gain=gains[i][i],
                             original_policy_hash=a['policy_hash'])
    d,r = 'r1_c4','r2_c4'
    sources['cross_d3_r2'] = splice(sources[d],functions(sources[r])[NAMES['repair']],
                                   'repair',validate_score_source)
    records['cross_d3_r2'] = dict(operation='direct_recombination',parents=[d,r],
                                  destroy=d,repair=r,local_gain=gains[2][1])
    for role, parent in [('repair',d),('destroy',r)]:
        folder = refinements[role]
        name = 'refine_'+role
        m, lineage, s = (read(folder/f) for f in ('manifest.json','lineage.json','summary.json'))
        if (m['protocol'] != 'rrce_refine_v1' or Path(m['probe']).resolve() != probe
                or m['input_hashes'] != inputs['probe'] or m['source_hashes'] != current
                or m['script_hash'] != sha(rrce_refine.__file__)
                or m['probe_script_hash'] != manifest['script_hash']
                or m['parent'] != parent or m['role'] != role
                or lineage['parent'] != parent or lineage['refined_role'] != role
                or lineage['fixed_role'] != ('destroy' if role=='repair' else 'repair')
                or m['parent_policy_hash'] != archive[parent]['policy_hash']
                or lineage['parent_policy_hash'] != archive[parent]['policy_hash']):
            raise ValueError(f'Refinement provenance mismatch: {folder}')
        if (s['status'] != 'complete' or s['valid_states'] != len(keys)
                or s['total_states'] != len(keys) or len(s['states']) != len(keys)
                or {(x['instance_id'],x['state_id']) for x in s['states']} != keys
                or not all(x['valid'] for x in s['states'])
                or s['policy_hash'] != lineage['policy_hash'] or s['candidate_hash'] != lineage['candidate_hash']):
            raise ValueError(f'Incomplete refinement: {folder}')
        source = checked_source(folder/'policy.py',folder/'candidate.py',lineage['policy_hash'],lineage['candidate_hash'])
        if sha(folder/'reply.py') != lineage['reply_hash']:
            raise ValueError(f'Reply hash mismatch: {folder}')
        merged = splice(sources[parent],(folder/'reply.py').read_text(encoding='utf-8'),role,validate_score_source)
        if source != merged:
            raise ValueError(f'Frozen role or reply changed: {folder}')
        native = {(x['instance_id'],x['state_id']):x['gain'] for x in rows
                  if x['destroy']==x['repair']==parent}
        for x in s['states']:
            if (not math.isfinite(x['child_gain']) or not math.isfinite(x['parent_gain'])
                    or abs(x['parent_gain']-native[x['instance_id'],x['state_id']]) > 1e-9):
                raise ValueError(f'Refinement parent gain mismatch: {folder}')
        # Same per-instance weighting as Phase 1, independent of state count.
        local_gain = mean(mean(x['child_gain'] for x in s['states'] if x['instance_id']==i)
                          for i in sorted({k[0] for k in keys}))
        sources[name] = source
        records[name] = dict(operation=role+'_refinement',parents=[parent],
                             destroy=name if role=='destroy' else parent,
                             repair=name if role=='repair' else parent,
                             local_gain=local_gain,original_policy_hash=lineage['policy_hash'])
        inputs[role] = {f:sha(folder/f) for f in ('manifest.json','lineage.json','summary.json','reply.py','policy.py','candidate.py')}
    return cfg, run, sources, records, inputs


def evaluate(study, names, records):
    """No local-gain gate; a worse local child may be a better long-run operator."""
    manual = study.evaluate('manual', study._pairs_for_label('manual'))
    if not manual['valid'] or any(r['makespan'] <= 0 for r in manual['rows']):
        raise RuntimeError('Manual baseline failed; refusing candidate scores')
    race = study.race_round(1, names, None)
    survivors = study.survivors()
    result = []
    for name in names:
        rec = study.archive[name]
        group = study.groups.get(name)
        row = dict(id=name, **records[name], status=rec['evaluation_status'],
                   eligible=name in survivors, score=group['score'] if group and group['valid'] else None)
        if row['score'] is not None:
            data = read(study.out/'development'/f'{name}.json')
            row['solves'] = [{k:r[k] for k in ('instance_id','seed','makespan','solve_seconds','end_to_end_seconds','iterations')}
                             for r in data['rows']]
        else:
            row['error'] = rec.get('error')
        result.append(row)
    return dict(status='complete' if all(r['score'] is not None for r in result) else 'incomplete',
                manual=[{k:r[k] for k in ('instance_id','seed','makespan','solve_seconds','end_to_end_seconds')}
                        for r in manual['rows']],
                llm_calls=0, candidates=result, survivors=survivors,
                best=survivors[0] if survivors else None, race=race,
                scope='SinglePair full solve; no online portfolio selection; no statistical pruning in debug mode')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--probe-dir',type=Path,required=True)
    parser.add_argument('--repair-dir',type=Path,required=True)
    parser.add_argument('--destroy-dir',type=Path,required=True)
    parser.add_argument('--output-dir',type=Path,required=True)
    parser.add_argument('--resume',action='store_true')
    args = parser.parse_args(argv)
    from .structural_evolution_v3 import ROOT, SOURCE_FILES, EvolutionV3
    probe,repair,destroy,out = ((ROOT/p).resolve() for p in
                               (args.probe_dir,args.repair_dir,args.destroy_dir,args.output_dir))
    if not out.is_relative_to(ROOT) or out==ROOT:
        raise ValueError('Output must be a new directory inside project')
    current = {p:sha(ROOT/p) for p in SOURCE_FILES}
    cfg,run,sources,records,inputs = load_cohort(ROOT,probe,{'repair':repair,'destroy':destroy},current)
    if any(out.is_relative_to(p) or p.is_relative_to(out) for p in (probe,repair,destroy,run)):
        raise ValueError('Output must be independent of all input runs')
    cfg['output_dir'] = out.relative_to(ROOT).as_posix()
    cfg['racing'] = {**cfg.get('racing',{}), 'mode':'debug'}
    plan = dict(protocol='rrce_singlepair_v1', script_hash=sha(__file__), source_run=str(run),
                input_dirs=[str(p) for p in (probe,repair,destroy)], inputs=inputs,
                source_hashes=current, candidates=records, config=cfg)
    if args.resume:
        if read(out/'rrce_manifest.json') != plan or read(out/'config.json') != cfg:
            raise ValueError('Resume manifest mismatch; use a fresh output directory')
        study = EvolutionV3(out/'config.json',resume=True)
    else:
        if out.exists():
            raise FileExistsError('Use a new output directory or --resume')
        with TemporaryDirectory() as temp:
            config = Path(temp)/'config.json'
            write(config,cfg)
            study = EvolutionV3(config)
        study.seed()
        for name,source in sources.items():
            folder = out/'sources'/name
            folder.mkdir()
            policy,candidate = folder/'policy.py',folder/'candidate.py'
            policy.write_text(source,encoding='utf-8')
            candidate.write_text(assemble_score_source(source),encoding='utf-8')
            study.archive[name] = dict(id=name,origin='llm',operation=records[name]['operation'],
                parents=records[name]['parents'],policy_source=str(policy.relative_to(ROOT)),policy_hash=sha(policy),
                source=str(candidate.relative_to(ROOT)),hash=sha(candidate),pair=[name+':destroy',name+':repair'],
                valid=True,evaluation_status='behavior_valid')
        study.persist()
        write(out/'rrce_manifest.json',plan)
    if study.entries['development'] != read(probe/'manifest.json')['entries']:
        raise ValueError('Current Development entries differ from probe')
    for name,source in sources.items():
        a=study.archive[name]
        if (a['pair'] != [name+':destroy',name+':repair'] or checked_source(ROOT/a['policy_source'],ROOT/a['source'],a['policy_hash'],a['hash']) != source):
            raise ValueError(f'Frozen evaluation source mismatch: {name}')
    if study.ledger:
        raise ValueError('Unexpected LLM ledger in offline evaluation')
    result = evaluate(study,list(sources),records)
    write(out/'summary.json',result)
    print(json.dumps(dict(stage='rrce_evaluate_complete',best=result['best'],survivors=result['survivors'],llm_calls=0)),flush=True)
    return 0 if result['status']=='complete' else 2


if __name__=='__main__':
    raise SystemExit(main())
