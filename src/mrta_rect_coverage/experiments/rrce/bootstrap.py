"""Build Generation 0 from the existing Direct D/R evidence. No LLM or solves."""
from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import textwrap

from ...llm.operator_evolution.operator_population import OperatorRecord, OperatorPopulation, file_hash, text_hash
from ...llm.operator_evolution.compatibility_graph import PairArchive, PairEvaluation, build_graph

ROOT = Path(__file__).resolve().parents[4]
INSTANCE_ID = 'development/HV-GEOM/R2_T20_0'
PANEL_ID = 'direct_cross_v1_HV-GEOM_R2_T20_0'
NATIVE_SOURCE = 'src/mrta_rect_coverage/heuristics/alns_solver.py'
MANUAL = {'D0': ('destroy','bottleneck_route_destroy','_bottleneck_route_destroy'),
          'R0': ('repair','regret_k_insertion','_regret_k_insertion')}
GENERATED = {'D1':'destroy_seeded','D2':'destroy_novel','R1':'repair_seeded','R2':'repair_novel'}


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip()]


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)+'\n', encoding='utf-8')


def native_method(source, method):
    """Extract exact native method body, not the similar prompt seed."""
    cls = next(n for n in ast.parse(source).body if isinstance(n,ast.ClassDef) and n.name=='ALNSSolver')
    node = next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name==method)
    return textwrap.dedent('\n'.join(source.splitlines()[node.lineno-1:node.end_lineno])).strip()


def make_population(root, source, cross_manifest, archive_dir):
    records = read_json(source/'candidates.json')
    pop=OperatorPopulation(capacity_per_role=5)
    native_path=root/NATIVE_SOURCE
    native_text=native_path.read_text(encoding='utf-8')
    dest=archive_dir/'sources/manual/alns_solver.py'
    dest.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(native_path,dest)
    for oid,(role,name,method) in MANUAL.items():
        pop.add(OperatorRecord(oid,role,'manual',0,name,dest.relative_to(archive_dir).as_posix(),
                               text_hash(native_method(native_text,method)),file_hash(dest),method,
                               status='validated',description='Native production manual operator',
                               provenance='Current native method; historical Cross Probe did not lock host source hashes.'))
    destdir=archive_dir/'sources/generated'
    destdir.mkdir(parents=True,exist_ok=True)
    for oid,key in GENERATED.items():
        rec=records[key]
        role=key.split('_')[0]
        original=source/'candidates'/(key+'.py')
        source_text=original.read_text(encoding='utf-8')
        info=cross_manifest['candidates'][key]
        if (rec['operator_type']!=role or not info['valid'] or
                text_hash(source_text)!=rec['sha256'] or rec['sha256']!=info['source_sha256'] or
                file_hash(original)!=rec['file_sha256'] or rec['file_sha256']!=info['file_sha256']):
            raise ValueError(f'Candidate identity mismatch: {key}')
        # Syntax only: original execution validity is backed by the imported records.
        compile(source_text,str(original),'exec')
        dest=destdir/(oid+'.py')
        shutil.copyfile(original,dest)
        parents={'D1':('D0',),'R1':('R0',)}.get(oid,())
        conditioned={'R1':('D1',),'R2':('D2',)}.get(oid,())
        pop.add(OperatorRecord(oid,role,rec['origin'],0,'llm_'+key,
                               dest.relative_to(archive_dir).as_posix(),rec['sha256'],rec['file_sha256'],role,
                               parent_ids=parents,conditioned_on=conditioned,status='validated',
                               description=rec.get('description',''),
                               provenance='Original Direct v1 candidate; seeded lineage refers to the manual prompt seed, not byte-identical native code.'))
    pop.set_active('destroy',['D0','D1','D2'])
    pop.set_active('repair',['R0','R1','R2'])
    return pop


def import_cross(population, archive, cross, manifest):
    states=read_json(cross/'states.json')
    if manifest['protocol']!='rrce_direct_cross_v1' or manifest['instance_id']!=INSTANCE_ID:
        raise ValueError('Expected existing Direct Cross v1 evidence')
    if file_hash(cross/'states.json')!=manifest['source_states_sha256']:
        raise ValueError('Frozen states bytes differ')
    state_map={s['state_id']:s for s in states}
    if len(state_map)!=len(states) or any(s['instance_id']!=INSTANCE_ID for s in states):
        raise ValueError('Unexpected states')
    archive.add_panel(PANEL_ID,INSTANCE_ID,list(state_map),
                      {k:manifest[k] for k in ('protocol','instance_sha256','source_states_sha256','remove_count','ls_max_iterations','rng','timing')})
    name_to_id={r.runtime_name:i for i,r in population.records.items()}
    rows=read_jsonl(cross/'cells.jsonl')
    for line,row in enumerate(rows,1):
        d,r=name_to_id[row['destroy']],name_to_id[row['repair']]
        population.pair(d,r)
        state=state_map[row['state_id']]
        if row['parent_makespan']!=state['makespan'] or row['seed']!=state['seed']:
            raise ValueError('Cross cell does not match frozen parent')
        workers=[*row.get('destroy_record',{}).get('worker_calls',[]),
                 *row.get('repair_record',{}).get('worker_calls',[])]
        fallbacks=[*row.get('destroy_record',{}).get('fallback_events',[]),
                   *row.get('repair_record',{}).get('fallback_events',[])]
        valid=bool(row['valid']) and not fallbacks and all(w['status']=='success' for w in workers)
        archive.add_cell(PairEvaluation(PANEL_ID,row['state_id'],d,r,valid,row['parent_makespan'],
                         row.get('makespan_pre_ls'),row.get('makespan_post_ls'),row.get('destroy_seconds'),
                         row.get('repair_seconds'),row.get('ls_seconds'),
                         any(w.get('process_started') for w in workers),
                         None if valid else str(row.get('error') or row.get('status') or 'fallback/worker failure'),
                         f'evidence/cross/cells.jsonl:{line}'))
    return rows


def import_batch(population, archive, batch, manifest):
    summary=read_json(batch/'summary.json')
    if manifest['protocol']!='rrce_portfolio_development_batch_v1' or summary['protocol']!=manifest['protocol']:
        raise ValueError('Expected current four-instance development batch')
    name_to_id={r.runtime_name:i for i,r in population.records.items()}
    conditions={c['condition']:[[name_to_id[d],name_to_id[r]] for d,r in c['pairs']] for c in manifest['conditions']}
    instances={e['instance_id']:e['sha256'] for e in manifest['instances']}
    for row in summary['rows']:
        pairs=conditions[row['condition']]
        for d,r in pairs:
            population.pair(d,r)
        if row['seed']!=manifest['seed'] or row['instance_id'] not in instances:
            raise ValueError('Batch observation differs from its manifest')
        archive.add_solve(dict(row,run_id='portfolio_development_001',pairs=pairs,
                               instance_sha256=instances[row['instance_id']],
                               budget_seconds=manifest['budget_seconds'],
                               evidence='evidence/batch/summary.json',
                               evaluation_type='fixed_pair' if len(pairs)==1 else 'portfolio'))
    if len(summary['rows'])!=summary['planned_runs'] or len(summary['rows'])!=len(instances)*len(conditions):
        raise ValueError('Batch count does not match the predeclared design')
    return summary


def run(root, source, cross, batch, output):
    root,source,cross,batch,output=(Path(p).resolve() for p in (root,source,cross,batch,output))
    if output.exists():
        raise FileExistsError(f'Choose a new output directory: {output}')
    if any(output.is_relative_to(p) or p.is_relative_to(output) for p in (source,cross,batch)):
        raise ValueError('Output must be separate from historical inputs')
    cm,bm=read_json(cross/'manifest.json'),read_json(batch/'manifest.json')
    candidate_hash=file_hash(source/'candidates.json')
    if cm['candidate_manifest_sha256']!=candidate_hash or bm['candidate_manifest_sha256']!=candidate_hash:
        raise ValueError('Cross and batch must refer to the current frozen candidate manifest')
    output.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix='.rrce_gen0_',dir=output.parent) as tmp:
        work=Path(tmp)/'run';work.mkdir()
        pop=make_population(root,source,cm,work)
        archive=PairArchive()
        import_cross(pop,archive,cross,cm)
        batch_summary=import_batch(pop,archive,batch,bm)
        graph=build_graph(pop,archive,PANEL_ID)
        # Preserve evidence byte-for-byte; avoid machine-specific absolute paths in new references.
        snapshot={}
        for key,directory,names in (
                ('generation',source,('candidates.json','experiment_config.json','generation_summary.json','smoke.json')),
                ('cross',cross,('manifest.json','states.json','cells.jsonl','destroy_calls.jsonl','summary.json')),
                ('batch',batch,('manifest.json','summary.json','group_summary.csv'))):
            for name in names:
                src=directory/name
                if not src.is_file():
                    # Optional supplementary generation/CSV records do not define the graph.
                    if name in ('generation_summary.json','smoke.json','experiment_config.json','group_summary.csv','destroy_calls.jsonl'):
                        continue
                    raise FileNotFoundError(src)
                dst=work/'evidence'/key/name;dst.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(src,dst);snapshot[dst.relative_to(work).as_posix()]=file_hash(dst)
        save(work/'generation_000.json',dict(schema_version=1,generation=0,population=pop.to_dict(),pair_archive=archive.to_dict()))
        save(work/'compatibility_graph.json',graph)
        native_current=file_hash(root/NATIVE_SOURCE)
        native_historical=bm.get('source_hashes',{}).get(NATIVE_SOURCE)
        manifest=dict(protocol='rrce_generation0_bootstrap_v1',generation=0,llm_requests=0,new_full_solves=0,
                      candidate_manifest_sha256=candidate_hash,source_evidence_sha256=snapshot,
                      native_source_current_sha256=native_current,native_source_batch_sha256=native_historical,
                      native_source_matches_batch=(native_current==native_historical if native_historical else None),
                      historical_cross_host_source_identity='not recorded in original Cross manifest',
                      source_hashes={r.operator_id:r.file_sha256 for r in pop.records.values()},
                      development_instances=[e['instance_id'] for e in bm['instances']],
                      available_cross_panels=list(archive.panels),
                      future_cross_panels='Other development panels are not yet evaluated; no fabricated edges.',
                      graph_policy='all active pairs; no pruning or weight initialization')
        save(work/'manifest.json',manifest)
        summary=dict(generation=0,destroy_count=len(pop.active['destroy']),repair_count=len(pop.active['repair']),
                     edge_count=len(graph['edges']),cross_cells=len(archive.cells),
                     valid_cross_cells=sum(c.valid for c in archive.cells.values()),
                     complete_states=len(graph['complete_state_ids']),fixed_full_solve_records=sum(len(r['pairs'])==1 for r in archive.solves.values()),
                     portfolio_full_solve_records=sum(len(r['pairs'])>1 for r in archive.solves.values()),
                     llm_requests=0,new_full_solves=0,native_source_matches_batch=manifest['native_source_matches_batch'],
                     groups=batch_summary['groups'],edges=[dict(destroy_id=e['destroy_id'],repair_id=e['repair_id'],
                         pre_gain_pct=e['pre_ls']['balanced_mean_gain_pct'],post_gain_pct=e['post_ls']['balanced_mean_gain_pct'],
                         interaction_pp=e['post_ls']['interaction_mean_pp'],valid=e['valid'],
                         warm_dr_ms=(1000*e['mean_warm_dr_seconds'] if e['mean_warm_dr_seconds'] is not None else None)) for e in graph['edges']])
        save(work/'summary.json',summary)
        work.rename(output)
    print(f'Generation 0 ready: {output}',flush=True)
    print(f"D={summary['destroy_count']}, R={summary['repair_count']}, edges={summary['edge_count']}, valid cells={summary['valid_cross_cells']}/{summary['cross_cells']}")
    print(f"Historical full solves: {summary['fixed_full_solve_records']} fixed / {summary['portfolio_full_solve_records']} portfolio; new solves=0, LLM requests=0")
    return summary


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source',type=Path,default=ROOT/'outputs/direct_dr_evolution_v1')
    p.add_argument('--cross',type=Path,default=ROOT/'outputs/direct_dr_cross_001')
    p.add_argument('--batch',type=Path,default=ROOT/'outputs/rrce_portfolio_development_001')
    p.add_argument('--output',type=Path,default=ROOT/'outputs/rrce_evolution_gen0_001')
    a=p.parse_args(argv)
    run(ROOT,a.source,a.cross,a.batch,a.output)


if __name__=='__main__':
    main()
