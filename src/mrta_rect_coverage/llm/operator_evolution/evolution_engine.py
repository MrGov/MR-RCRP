"""RRCE offline discovery: generation, pair rollouts, selection and library export."""
from __future__ import annotations

from contextlib import ExitStack
from itertools import product
import json
from pathlib import Path
import random
import shutil
from time import perf_counter
from statistics import mean
import math
import ast
import textwrap

from .operator_population import OperatorPopulation, OperatorRecord, file_hash, text_hash
from .operator_evaluator import PairEvaluator
from .rrce_generation_policy import (generation_prompt, behavior_representatives,
                                     crossover_partner, joint_partner, PROMPT_PROTOCOL)

NATIVE = {
    'destroy': ('random_destroy','bottleneck_route_destroy','geometry_aware_destroy'),
    'repair': ('greedy_insertion','regret_k_insertion','bottleneck_balancing_insertion'),
}
MANUAL_PAIR = ('D1','R1')
# Predeclared baseline; never selected by the current run's rollout scores.
# IDs refer to the unchanged NATIVE ordering above.
PRESET_MANUAL_PAIRS = (('D0','R0'),('D0','R1'),('D1','R1'),('D2','R2'))
MANUAL_DS = ('D0','D1','D2')
MANUAL_RS = ('R0','R1','R2')
PORTFOLIO_SIZE = len(PRESET_MANUAL_PAIRS)



def save(path, data):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False,default=str)+'\n',encoding='utf-8')
    tmp.replace(path)


def source_method(source, name):
    cls=next(n for n in ast.parse(source).body if isinstance(n,ast.ClassDef) and n.name=='ALNSSolver')
    node=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name==name)
    return textwrap.dedent('\n'.join(source.splitlines()[node.lineno-1:node.end_lineno])).strip()


def initialize_manual(root, output, capacity):
    pop=OperatorPopulation(capacity)
    native=root/'src/mrta_rect_coverage/heuristics/alns_solver.py'
    dest=output/'sources/manual/alns_solver.py';dest.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(native,dest);source=dest.read_text(encoding='utf-8')
    for role, names in NATIVE.items():
        ids=[]
        for name in names:
            oid=pop.next_id(role); method='_'+name
            pop.add(OperatorRecord(oid,role,'manual',0,name,dest.relative_to(output).as_posix(),
                       text_hash(source_method(source,method)),file_hash(dest),method,status='validated',
                       description=name,provenance='Native ALNSSolver'))
            ids.append(oid)
        pop.set_active(role,ids)
    return pop


def valid_edges(graph):
    return sorted((e for e in graph['edges'] if e['status']=='valid'),
                  key=lambda e:(-e['fitness'],e['destroy_id'],e['repair_id']))


def ids(edge):
    return edge['destroy_id'],edge['repair_id']


def complementary_edge(graph):
    """Positive residual among the better half of measured pairs, if available."""
    edges=valid_edges(graph)
    shortlist=edges[:max(1,(len(edges)+1)//2)]
    choices=[e for e in shortlist if e['interaction'] is not None and e['interaction']>1e-12]
    return max(choices,key=lambda e:(e['interaction'],e['fitness'])) if choices else None


def _utility_vectors(graph, cost_penalty=.005):
    """Gain per common episode, with a small penalty per doubling of runtime.

    Keep raw fitness separate. Missing/failed edges never become observations.
    For older synthetic fixtures without episode vectors use the aggregate only.
    """
    edges=valid_edges(graph)
    if not edges: return {}, {}
    gains={ids(e):tuple(e.get('episode_gains') or [e['fitness']]) for e in edges}
    size=len(next(iter(gains.values())))
    if any(len(v)!=size for v in gains.values()):
        raise ValueError('Unequal episode panels')
    times={ids(e):tuple(e.get('episode_seconds') or [e.get('mean_seconds') or 1.]*size) for e in edges}
    fastest=[min(max(1e-9,v[k]) for v in times.values()) for k in range(size)]
    utility={p:tuple(g-cost_penalty*math.log2(max(1.,t/f)) for g,t,f in zip(v,times[p],fastest))
             for p,v in gains.items()}
    return gains,utility


def _coverage(vectors):
    vectors=list(vectors)
    return mean(max(0.,*column) for column in zip(*vectors)) if vectors else 0.


def select_survivors(graph, capacity, cost_penalty=.005):
    """Choose complete edge endpoints, retaining reference and raw elite.

    Cover both common episodes and opposite-role/episode niches. The second
    term protects a repair that helps weak destroys (and vice versa) even
    when it is not the global winner. No unmeasured edge is given credit.
    """
    edges=valid_edges(graph)
    if not edges: raise RuntimeError('No valid D/R pair')
    gains,u=_utility_vectors(graph,cost_penalty)
    chosen={'destroy':[],'repair':[]}
    def add(p):
        for role,oid in zip(('destroy','repair'),p):
            if oid not in chosen[role]:chosen[role].append(oid)
    def fits(p):
        return all(len(chosen[role])+(oid not in chosen[role])<=capacity for role,oid in zip(('destroy','repair'),p))
    def objective(ds,rs):
        covered=_coverage(v for (d,r),v in u.items() if d in ds and r in rs)
        # Role coverage is over the entire evaluated opposite pool, not just
        # the surviving partners. It measures potential for future recombination.
        d_niches=mean(_coverage(v for (d,r),v in u.items() if d in ds and r==other) for other in graph['repair'])
        r_niches=mean(_coverage(v for (d,r),v in u.items() if r in rs and d==other) for other in graph['destroy'])
        return covered + .5*(d_niches+r_niches)
    for p in (MANUAL_PAIR,ids(edges[0])):
        if p in u and fits(p):add(p)
    while True:
        candidates=[p for p in u if fits(p) and (p[0] not in chosen['destroy'] or p[1] not in chosen['repair'])]
        if not candidates:break
        current=objective(*chosen.values())
        def rank(p):
            ds=set(chosen['destroy'])|{p[0]};rs=set(chosen['repair'])|{p[1]}
            added=(p[0] not in chosen['destroy'])+(p[1] not in chosen['repair'])
            return ((objective(ds,rs)-current)/added,mean(u[p]),mean(gains[p]))
        add(max(candidates,key=rank))
    return chosen


def select_portfolio(graph, max_edges, cost_penalty=.005, min_edges=4):
    """Compact online subset. No compulsory active-node coverage.

    Start with the best cost-aware edge and native reference, then add complementary episode
    coverage. After coverage saturates fill only to min_edges by utility.
    """
    gains,u=_utility_vectors(graph,cost_penalty)
    if not u:raise ValueError('No valid deployment')
    chosen=[max(u,key=lambda p:(mean(u[p]),mean(gains[p])))]
    # The predefined native reference is one deployment anchor, not universal
    # node coverage. The reference stays available for cooperative search.
    if max_edges>1 and MANUAL_PAIR in u and MANUAL_PAIR not in chosen:
        chosen.append(MANUAL_PAIR)
    while len(chosen)<min(max_edges,len(u)):
        current=_coverage(u[p] for p in chosen)
        remaining=[p for p in u if p not in chosen]
        def rank(p):return (_coverage(u[q] for q in [*chosen,p])-current,mean(u[p]),mean(gains[p]))
        best=max(remaining,key=rank)
        if rank(best)[0]<=1e-12 and len(chosen)>=min_edges:break
        chosen.append(best)
    quality={p:mean(u[p]) for p in chosen};lo,hi=min(quality.values()),max(quality.values())
    return [dict(pair=list(p),fitness=mean(gains[p]),selection_utility=quality[p],
                 initial_weight=(1. if hi-lo<1e-12 else .5+(quality[p]-lo)/(hi-lo))) for p in chosen]



def preset_manual_portfolio():
    """B2-1: four fixed manual edges, no offline scores or learned priors."""
    return [dict(pair=list(p),fitness=None,selection_utility=None,initial_weight=1.,
                 source='predeclared_manual') for p in PRESET_MANUAL_PAIRS]


def four_edge_portfolio(graph, cost_penalty, *, manual_graph=None):
    """Exactly four deployment edges, using the existing portfolio selector.

    If behavioral pruning leaves fewer than four valid active edges, fill the
    candidate pool with *already evaluated* native edges (no additional rollout
    or LLM call). Deployment membership is separate from evolutionary survival.
    """
    candidate_graph = graph
    supplements = []
    if len(valid_edges(graph)) < PORTFOLIO_SIZE and manual_graph is not None:
        known = {ids(e) for e in valid_edges(graph)}
        supplements = [e for e in valid_edges(manual_graph) if ids(e) not in known]
        # Avoid duplicate keys (including previously unmeasured/invalid edges).
        additions = {ids(e) for e in supplements}
        candidate_graph = {**graph, 'edges':[e for e in graph['edges'] if ids(e) not in additions]+supplements}
    selected = select_portfolio(candidate_graph,PORTFOLIO_SIZE,cost_penalty,PORTFOLIO_SIZE)
    if len(selected) != PORTFOLIO_SIZE:
        raise RuntimeError('Fewer than four valid edges; cannot perform a matched-size benchmark')
    supplemental_ids = {ids(e) for e in supplements}
    for e in selected:
        # Keep the original offline utility-derived prior for reproducibility,
        # but use equal starting weights for all three online benchmark arms.
        e['offline_weight_prior'] = e['initial_weight']
        e['initial_weight'] = 1.
        e['source'] = 'evaluated_manual_supplement' if tuple(e['pair']) in supplemental_ids else 'evaluated_edge'
    return selected


CANONICAL_MODULES={'MultiRobotSolution':'mrta_rect_coverage.core.models',
                   'DestroyResult':'mrta_rect_coverage.llm.operator_evolution.protocols',
                   'RepairResult':'mrta_rect_coverage.llm.operator_evolution.protocols'}


def assemble_candidate_source(code, role):
    """Supply the shared result types, without changing generated D/R logic.

    A candidate may use the canonical imports itself; it may not create or
    shadow those public classes. Keep future imports legal and preserve raw code.
    """
    tree=ast.parse(code)
    names={'MultiRobotSolution','DestroyResult' if role=='destroy' else 'RepairResult'}
    present=set()
    for node in ast.walk(tree):
        if isinstance(node,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)) and node.name in CANONICAL_MODULES:
            raise ValueError(f'Do not redefine public type {node.name}; use the project import')
        if isinstance(node,ast.Name) and isinstance(node.ctx,(ast.Store,ast.Del)) and node.id in CANONICAL_MODULES:
            raise ValueError(f'Do not shadow public type {node.id}')
        if isinstance(node,ast.arg) and node.arg in CANONICAL_MODULES:
            raise ValueError(f'Do not shadow public type {node.arg}')
        if isinstance(node,(ast.ImportFrom,ast.Import)):
            for alias in node.names:
                binding=alias.asname or (alias.name.split('.')[0] if isinstance(node,ast.Import) else alias.name)
                if binding in CANONICAL_MODULES:
                    if not isinstance(node,ast.ImportFrom) or node.level or node.module!=CANONICAL_MODULES[binding] or alias.name!=binding:
                        raise ValueError(f'Use canonical import for {binding}')
                    if node in tree.body:present.add(binding)
    lines=code.splitlines(keepends=True);index=0
    for i,node in enumerate(tree.body):
        if (i==0 and isinstance(node,ast.Expr) and isinstance(node.value,ast.Constant) and isinstance(node.value.value,str)) or (isinstance(node,ast.ImportFrom) and node.module=='__future__'):
            index=node.end_lineno
        else:break
    imports=''.join(f'from {CANONICAL_MODULES[name]} import {name}\n' for name in sorted(names-present))
    if not imports:return code
    prefix=''.join(lines[:index]);suffix=''.join(lines[index:])
    return prefix+('\n' if prefix and not prefix.endswith('\n') else '')+imports+'\n'+suffix


def select_parent(graph, role, rng, exclude=()):
    nodes=[n for n in graph['nodes'] if n['role']==role and n['partners'] and n['operator_id'] not in exclude]
    nodes.sort(key=lambda n:(-n['best_pair'],-n['observed_mean'],n['operator_id']))
    return rng.choices(nodes,weights=list(range(len(nodes),0,-1)))[0]['operator_id'] if nodes else None


def anchor_for(graph, oid, role):
    field='destroy_id' if role=='destroy' else 'repair_id'
    opposite='repair_id' if role=='destroy' else 'destroy_id'
    return next(e[opposite] for e in valid_edges(graph) if e[field]==oid)


class EvolutionEngine:
    def __init__(self, root, output, config, instances, provider, evaluator_factory=PairEvaluator):
        self.root,self.output,self.config=Path(root),Path(output),config
        self.instances,self.provider=instances,provider
        self.evaluator_factory=evaluator_factory
        self.rng=random.Random(config['evolution_seed'])
        self.requests=[];self.generations=[];self.pop=None;self.evaluator=None
        self.started=perf_counter()

    def _source(self, oid):
        r=self.pop.records[oid];s=self.pop.source_file(self.output,oid).read_text(encoding='utf-8')
        if r.origin!='manual':return s
        # Include the native helper used by a reference where it matters.
        methods=[r.entrypoint]
        if r.entrypoint in ('_greedy_insertion','_bottleneck_balancing_insertion'):
            methods.append('_best_insertion_for_task')
        if r.role=='destroy':methods.append('_remove_tasks')
        return '\n\n'.join(source_method(s,name) for name in methods)

    def _prompt(self, role, action, generation, parents, anchor, graph, feedback=None):
        descriptions=[dict(id=i,role=r,description=self.pop.records[i].description[:240],
                           origin=self.pop.records[i].origin)
                      for r,members in self.pop.active.items() for i in members]
        redundancy=[item for g in self.generations for item in g.get('behavior_redundancy',[])]
        return generation_prompt(role,action,generation,parents=parents,anchor=anchor,
                                 sources=self._source,graph=graph,descriptions=descriptions,
                                 feedback=feedback,redundancy=redundancy,
                                 intensity_config=self.config)

    def _remove_redundancy(self, ds, rs):
        selected,decisions=behavior_representatives(ds,rs,self.evaluator.records)
        for row in decisions:
            print(f"  Redundant {row['role']} traces: {row['redundant']} -> {row['representative']}",flush=True)
        return self.evaluator.graph(selected['destroy'],selected['repair']),decisions

    def _checkpoint(self, generation):
        save(self.output/'requests.json',self.requests)
        save(self.output/'rollout_archive.json',list(self.evaluator.records.values()))
        save(self.output/'population_working.json',self.pop.to_dict())

    def _generate(self, role, action, generation, parents, anchor, graph, partners):
        from .candidate_security import validate_candidate_source, code_sha256
        feedback=None;previous=None
        for attempt in range(1+self.config['max_self_debug_per_slot']):
            call=len(self.requests)+1
            prompt=self._prompt(role,action,generation,parents,anchor,graph,feedback)
            path=self.output/'prompts'/f'{call:03d}_{role}.txt';path.parent.mkdir(exist_ok=True)
            path.write_text(prompt,encoding='utf-8')
            raw=self.output/'raw_responses'/f'generate_{role}_round_{call:03d}_raw.txt'
            req=dict(call=call,generation=generation,role=role,action=action,parents=list(parents),anchor=anchor,attempt=attempt,status='started')
            self.requests.append(req);save(self.output/'requests.json',self.requests)
            # A provider/config/network error is not a candidate error. Stop
            # rather than retrying every slot against a broken API.
            try:
                drafts=self.provider.generate_operator_candidates(prompt,1,role,call)
                req['provider_metadata']=dict(getattr(self.provider,'last_call_metadata',{}))
            except Exception as exc:
                req.update(status='provider_error',error=f'{type(exc).__name__}: {exc}')
                self._checkpoint(generation);raise
            if not drafts:
                detail = getattr(self.provider,'last_call_metadata',{}).get('parse_error')
                feedback='No usable program. Return STRATEGY followed by CODE and one complete Python code block.'
                if detail:feedback+='\n'+str(detail)
                if raw.is_file():feedback+='\nRaw response:\n'+raw.read_text(encoding='utf-8')[:8000]
                req.update(status='parse_error',error=feedback);self._checkpoint(generation);continue
            draft=drafts[0];code=draft.code
            if not isinstance(code,str) or not code.strip():
                feedback='Missing nonempty Python source';req.update(status='empty_source',error=feedback);self._checkpoint(generation);continue
            oid=self.pop.next_id(role)
            dest=self.output/'sources/generated'/f'{oid}.py';dest.parent.mkdir(parents=True,exist_ok=True)
            raw_code=self.output/'drafts'/f'{call:03d}_{oid}.py';raw_code.parent.mkdir(exist_ok=True)
            raw_code.write_bytes(code.encode('utf-8'));req['raw_draft']=raw_code.relative_to(self.output).as_posix()
            assembly_error=None
            try:source=assemble_candidate_source(code,role)
            except (ValueError,SyntaxError) as exc:
                assembly_error=exc;source=code
            dest.write_bytes(source.encode('utf-8'))
            source=dest.read_text(encoding='utf-8');digest=code_sha256(source)
            req['interface_imports_added']=source!=code.replace('\r\n','\n').replace('\r','\n')
            duplicate=next((r.operator_id for r in self.pop.records.values() if r.role==role and r.source_sha256==digest),None)
            self.pop.add(OperatorRecord(oid,role,'self_debug' if attempt else action,generation,'llm_rrce_'+oid,
                         dest.relative_to(self.output).as_posix(),digest,file_hash(dest),role,
                         parent_ids=tuple(dict.fromkeys([*parents,*([previous] if previous else [])])),
                         conditioned_on=(anchor,) if anchor else (),description=str(draft.description),
                         provenance=f'provider call {call}'))
            req['candidate_id']=oid
            if duplicate:
                self.pop.mark_validated(oid,False);req.update(status='duplicate',duplicate_of=duplicate)
                self._checkpoint(generation);return None
            try:
                if assembly_error is not None:raise assembly_error
                validate_candidate_source(source,role);compile(source,str(dest),'exec')
            except (ValueError,SyntaxError) as exc:
                self.pop.mark_validated(oid,False);previous=oid
                feedback=f'{type(exc).__name__}: {exc}\nFailed source:\n'+source
                req.update(status='static_error',error=feedback);self._checkpoint(generation);continue
            pairs=[(oid,p) if role=='destroy' else (p,oid) for p in partners]
            results=[self.evaluator.evaluate(p) for p in pairs]
            valid=any(e['valid'] for e in results)
            self.pop.mark_validated(oid,valid)
            req.update(status='evaluated' if valid else 'no_valid_pair',valid_pairs=sum(e['valid'] for e in results),evaluated_pairs=len(results))
            self._checkpoint(generation)
            if valid:return oid
            self.evaluator.close_operator(oid)
            # Only clear source/contract/runtime errors attributable to this
            # candidate are repaired; timeouts/communication/partner failures
            # remain failed evidence and do not consume arbitrary extra calls.
            failures=[row['failure'] for e in results for row in e['episodes'] if row.get('failure')]
            own=next((f for f in failures if f.get('operator_name')=='llm_rrce_'+oid and
                      f.get('execution_status') in ('invalid_result','invalid_solution','validation_failed','runtime_error') and
                      'communication' not in str(f.get('reason','')).lower()),None)
            if not own:return None
            feedback=json.dumps(own,ensure_ascii=False,default=str)+'\nFailed source:\n'+source;previous=oid
        return None

    def _snapshot(self, generation, graph, action, children, redundancy=()):
        data=dict(generation=generation,action=action,children=children,active={k:list(v) for k,v in self.pop.active.items()},
                  best_pair=valid_edges(graph)[0],provider_calls=len(self.requests),
                  measured_pairs=len(self.evaluator.records),behavior_redundancy=list(redundancy))
        self.generations.append(data)
        save(self.output/f'generation_{generation:03d}.json',dict(**data,population=self.pop.to_dict(),graph=graph,rng_state=self.rng.getstate()))
        self._checkpoint(generation)
        print(f"Generation {generation}: best {ids(data['best_pair'])} fitness={data['best_pair']['fitness']:.6f}",flush=True)

    def _restore_completed_generation(self):
        """Restore a completed generation; keep interrupted-call evidence archived."""
        def read(path):
            return json.loads(path.read_text(encoding='utf-8'))
        snapshots=sorted(self.output.glob('generation_[0-9][0-9][0-9].json'))
        if not snapshots:
            raise ValueError('No completed generation available for recovery')
        history=[read(p) for p in snapshots]
        last=history[-1]
        if [g['generation'] for g in history]!=list(range(len(history))):
            raise ValueError('Generation snapshots must be contiguous from G0')
        self.requests=read(self.output/'requests.json')
        self.pop=OperatorPopulation.from_dict(read(self.output/'population_working.json'))
        for role,members in last['active'].items():
            self.pop.set_active(role,members)
        for record in self.pop.records.values():
            self.pop.source_file(self.output,record.operator_id)
        self.generations=[{k:v for k,v in g.items() if k not in ('population','graph','rng_state')} for g in history]
        self.resume_generation=last['generation']
        # The old v1.1 snapshots did not store RNG state. Parent sampling in
        # that version occurs only during homogeneous crossover (D then R).
        if 'rng_state' in last:
            def as_tuple(x):
                return tuple(as_tuple(v) for v in x) if isinstance(x,list) else x
            self.rng.setstate(as_tuple(last['rng_state']))
        else:
            for previous, current in zip(history,history[1:]):
                if current['action']=='homogeneous_crossover':
                    for role in ('destroy','repair'):
                        first=select_parent(previous['graph'],role,self.rng)
                        select_parent(previous['graph'],role,self.rng,exclude=[first])
        archive=read(self.output/'rollout_archive.json')
        return last, archive

    def discover(self, *, resume=False):
        self.resume_generation=None
        if resume:
            last, archive=self._restore_completed_generation()
        else:
            self.pop=initialize_manual(self.root,self.output,self.config['operator_capacity_per_role'])
        with ExitStack() as stack:
            self.evaluator=self.evaluator_factory(self.instances,self.config,self.output,self.pop,stack)
            if resume:
                self.evaluator.records={(r['destroy_id'],r['repair_id']):r for r in archive}
                # Cache the common episode routes so new rollouts use the same panel.
                for record in archive:
                    for row in record['episodes']:
                        if 'initial_routes' in row:
                            key=(row['instance_id'],row['seed'])
                            previous=self.evaluator.initial_routes.setdefault(key,row['initial_routes'])
                            if previous!=row['initial_routes']:
                                raise ValueError(f'Archived initial routes differ for {key}')
                for (iid,seed), routes in self.evaluator.initial_routes.items():
                    if self.evaluator.initializations.get(iid,{}).get('routes') != routes:
                        raise ValueError(f'Resumed common initialization differs: {iid}, seed={seed}')
                graph=self.evaluator.graph(self.pop.active['destroy'],self.pop.active['repair'])
                if graph!=last['graph']:
                    raise ValueError('Recovered active graph differs from completed snapshot')
                start_generation=last['generation']+1
                print(f'Resume: G{last["generation"]} complete; {len(archive)} cached pairs; next G{start_generation}',flush=True)
            else:
                # Start from actual native manual operators, not archived results.
                self.evaluator.ensure_rectangle(self.pop.active['destroy'],self.pop.active['repair'])
                graph=self.evaluator.graph(self.pop.active['destroy'],self.pop.active['repair'])
                if not valid_edges(graph):raise RuntimeError('Manual initialization failed')
                manual_elite=ids(valid_edges(graph)[0])
                initial_children=[]
                for role in ('destroy','repair'):
                    opposite='repair' if role=='destroy' else 'destroy'
                    for action in ('seeded','de_novo'):
                        best=valid_edges(graph)[0]
                        index=0 if role=='destroy' else 1
                        parent=manual_elite[index]
                        anchor=manual_elite[1-index] if action=='seeded' else ids(best)[1-index]
                        child=self._generate(role,action,0,[parent] if action=='seeded' else [],anchor,graph,list(self.pop.active[opposite]))
                        if child:
                            self.pop.set_active(role,[*self.pop.active[role],child]);initial_children.append(child)
                        graph=self.evaluator.graph(self.pop.active['destroy'],self.pop.active['repair'])
                graph,redundancy=self._remove_redundancy(self.pop.active['destroy'],self.pop.active['repair'])
                for role in ('destroy','repair'):self.pop.set_active(role,graph[role])
                self._snapshot(0,graph,'initialize',initial_children,redundancy)
                start_generation=1
            actions=('single_side_refine','homogeneous_crossover','reflective_redesign','joint_crossover','efficiency_diversity')
            for generation in range(start_generation,self.config['upper_generations']+1):
                action=actions[(generation-1)%len(actions)]
                before={k:list(v) for k,v in self.pop.active.items()};children={}
                elite=valid_edges(graph)[0]
                joint_edges=[elite]
                if action=='joint_crossover':
                    other=joint_partner(graph,elite)
                    if other:joint_edges.append(other)
                print(f'Generation {generation}: {action}',flush=True)
                for role in ('destroy','repair'):
                    index=0 if role=='destroy' else 1;opposite='repair' if role=='destroy' else 'destroy'
                    role_action=action
                    if action=='efficiency_diversity':
                        role_action='diversity_injection' if role=='destroy' else 'efficiency_improvement'
                    if role_action=='diversity_injection':
                        parents=[];anchor=ids(elite)[1-index]
                    elif role_action=='reflective_redesign':
                        nodes=[n for n in graph['nodes'] if n['role']==role and n['partners']]
                        parent=min(nodes,key=lambda n:(n['best_pair'],n['observed_mean'],n['operator_id']))['operator_id']
                        parents=[parent];anchor=anchor_for(graph,parent,role)
                    elif role_action=='efficiency_improvement':
                        # Choose a competitive slow generated repair if one exists.
                        eligible=[e for e in valid_edges(graph) if self.pop.records[e['repair_id']].origin!='manual']
                        if eligible:
                            shortlist=eligible[:max(1,(len(eligible)+1)//2)]
                            edge=max(shortlist,key=lambda e:e['mean_seconds'] or 0.)
                        else:edge=elite
                        parents=[edge['repair_id']];anchor=edge['destroy_id']
                    elif action=='joint_crossover':
                        parents=list(dict.fromkeys(ids(e)[index] for e in joint_edges));anchor=ids(elite)[1-index]
                        if role=='repair' and children.get('destroy'):anchor=children['destroy']
                    elif action=='single_side_refine':
                        # Start from a measured compatible edge, not separate best nodes.
                        edge=elite;parents=[ids(edge)[index]];anchor=ids(edge)[1-index]
                    else:
                        parent=ids(elite)[index];parents=[parent];anchor=anchor_for(graph,parent,role)
                        if action=='homogeneous_crossover':
                            second=crossover_partner(graph,role,parent)
                            if second:parents.append(second)
                    partners=list(before[opposite])
                    if opposite in children:partners.append(children[opposite])
                    prompt_graph=graph
                    if action=='joint_crossover' and role=='repair' and children.get('destroy'):
                        prompt_graph=self.evaluator.graph([*before['destroy'],children['destroy']],before['repair'])
                    child=self._generate(role,role_action,generation,parents,anchor,prompt_graph,partners)
                    if child:children[role]=child
                # Both proposals are measured against old partners. New-new
                # cross-play is included when both survive execution validation.
                ds=before['destroy']+([children['destroy']] if 'destroy' in children else [])
                rs=before['repair']+([children['repair']] if 'repair' in children else [])
                self.evaluator.ensure_rectangle(ds,rs)
                expanded,redundancy=self._remove_redundancy(ds,rs)
                selected=select_survivors(expanded,self.pop.capacity_per_role,self.config.get('selection_cost_penalty',.005))
                for role,members in selected.items():self.pop.set_active(role,members)
                graph=self.evaluator.graph(self.pop.active['destroy'],self.pop.active['repair'])
                for oid in list(self.evaluator.workers):
                    if oid not in self.pop.active[self.pop.records[oid].role]:self.evaluator.close_operator(oid)
                self._snapshot(generation,graph,action,list(children.values()),redundancy)
            # Native 3x3 scores were already obtained before the first LLM call.
            # Reuse the same cached panel for B2, even if a native member was
            # later eliminated from the evolutionary active pools.
            manual_graph=self.evaluator.graph(MANUAL_DS,MANUAL_RS)
            cost_penalty=self.config.get('selection_cost_penalty',.005)
            b2_portfolio=four_edge_portfolio(manual_graph,cost_penalty)
            portfolio=four_edge_portfolio(graph,cost_penalty,manual_graph=manual_graph)
            library=dict(schema='rrce_operator_library_v1',population=self.pop.to_dict(),graph=graph,portfolio=portfolio,
                         selection_policy='episode and partner coverage; matched-trace redundancy preference; soft log2 runtime cost; sparse deployment',
                         discovery_revision='rrce_v1_5',prompt_protocol=PROMPT_PROTOCOL,
                         initialization_protocol='rrce_best_of_five_initial_ls_v1',
                         manual_graph=manual_graph,b2_portfolio=b2_portfolio,
                         b2_1_portfolio=preset_manual_portfolio(),
                         available_conditions=['rrce','b2','b2-1'],
                         online_weight_initialization='equal_1.0',
                         behavior_redundancy=[item for g in self.generations for item in g.get('behavior_redundancy',[])],
                         generated_deployed_count=len({oid for edge in portfolio for oid in edge['pair'] if self.pop.records[oid].origin!='manual'}),
                         discovery_config=self.config,provider_calls=len(self.requests),generations=self.generations,
                         discovery_seconds=perf_counter()-self.started,
                         discovery_time_scope='resume segment only; prior discovery time unavailable' if resume else 'complete discovery',
                         resumed_from_generation=self.resume_generation,
                         provider_error_calls=sum(r.get('status')=='provider_error' for r in self.requests),
                         generated_active_count=sum(self.pop.records[i].origin!='manual' for members in self.pop.active.values() for i in members),
                         evaluation_scope='development only; common Best-of-five + initial LS; fixed D/R/Priced LS/SA move budget; generated timeout remains bounded')
            save(self.output/'library.json',library)
            save(self.output/'discovery_summary.json',dict(
                upper_generations=self.config['upper_generations'], upper_lns_iterations=self.config['upper_lns_iterations'],
                active=library['population']['active'], generated_active_count=library['generated_active_count'],
                generated_deployed_count=library['generated_deployed_count'],
                selection_policy=library['selection_policy'],discovery_revision=library['discovery_revision'],
                prompt_protocol=library['prompt_protocol'],
                behavior_redundancy=library['behavior_redundancy'],
                provider_calls=library['provider_calls'], max_controller_calls=(4+2*self.config['upper_generations'])*(1+self.config['max_self_debug_per_slot']),
                valid_pairs=sum(r['valid'] for r in self.evaluator.records.values()), measured_pairs=len(self.evaluator.records),
                completed_moves=sum(r.get('completed_moves',0) for r in self.evaluator.records.values()),
                generations=self.generations, portfolio=portfolio, b2_portfolio=b2_portfolio, b2_1_portfolio=library['b2_1_portfolio'], discovery_seconds=library['discovery_seconds'],
                discovery_time_scope=library['discovery_time_scope'], resumed_from_generation=self.resume_generation,
                provider_error_calls=library['provider_error_calls'],
                note='Development-only discovery; final timed performance not inferred from rollout fitness.'))
            return library
