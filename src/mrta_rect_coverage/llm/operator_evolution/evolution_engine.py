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

NATIVE = {
    'destroy': ('random_destroy','bottleneck_route_destroy','geometry_aware_destroy'),
    'repair': ('greedy_insertion','regret_k_insertion','bottleneck_balancing_insertion'),
}
MANUAL_PAIR = ('D1','R1')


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
    # node coverage. Upper no-LS quality need not transfer to lower Priced LS.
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
        return source_method(s,r.entrypoint) if r.origin=='manual' else s

    def _prompt(self, role, action, generation, parents, anchor, graph, feedback=None):
        from ..prompts.direct_dr import (build_direct_destroy_prompt,build_direct_repair_prompt,
                                         MANUAL_DESTROY_SEED,MANUAL_REPAIR_SEED)
        # Executable starting examples for the initial seeded slots. Native
        # methods in later prompts are reference logic, not a compatible API.
        if action=='seeded':seed=MANUAL_DESTROY_SEED if role=='destroy' else MANUAL_REPAIR_SEED
        elif parents and self.pop.records[parents[0]].origin!='manual':seed=self._source(parents[0])
        else:seed=None
        kwargs=dict(round_id=generation,seed_source=seed,mode='seeded' if seed else 'de_novo',n=1)
        if role=='destroy':prompt=build_direct_destroy_prompt(**kwargs)
        else:prompt=build_direct_repair_prompt(**kwargs,destroy_source=self._source(anchor))
        relevant=[e for e in valid_edges(graph) if any(p in ids(e) for p in parents) or anchor in ids(e)]
        concise=[{k:e[k] for k in ('destroy_id','repair_id','fitness','interaction','mean_seconds')} for e in relevant]
        pool=[dict(id=i,description=self.pop.records[i].description[:220],origin=self.pop.records[i].origin)
              for ids_ in self.pop.active.values() for i in ids_]
        prompt+='\n\n[RRCE evolution context]\nAction: '+action+'\n'
        prompt+='Fitness = mean relative best-so-far makespan gain over fixed-length single-solution LNS episodes, without LS. Higher is better. Runtime is a soft selection cost; improve quality without unnecessary work.\n'
        prompt+='Active strategies: '+json.dumps(pool,ensure_ascii=False)+'\n'
        prompt+='Measured pair evidence: '+json.dumps(concise,ensure_ascii=False)+'\n'
        prompt+='These are measured observations, not a proof of causal synergy.\n'
        for p in parents:
            prompt+=f'Parent {p} (native methods are reference only; obey the standalone function interface):\n'+self._source(p)+'\n'
        if anchor:
            prompt+=f'Fixed or preferred opposite-role partner {anchor}:\n'+self._source(anchor)+'\n'
        if action=='joint_crossover':
            prompt+='Combine strengths of parent strategies and coordinate with the described partner. Generate only this role now.\n'
        elif action=='single_side_refine':
            prompt+='Keep the opposite partner fixed; improve this role for its structural behavior, but remain valid with other partners.\n'
        elif action=='homogeneous_crossover':
            prompt+='Combine distinct strengths of the same-role parents into a new algorithm.\n'
        elif action=='mutation':
            prompt+='Change the parent algorithm meaningfully, not just names or formatting.\n'
        prompt+=('Use the exact declared context APIs. No fabricated APIs or instance-specific constants. '
                 'Preserve retained robot membership and order. Optimize global makespan, not an isolated robot cost. '
                 'For Repair, recompute insertion options as routes change and account for all robots in projected makespan. '
                 'For Destroy, do not erase meaningful rankings by shuffling the entire ranked list. '
                 'Avoid redundant cost calculations and repeated identical moves; use the supplied rng. '
                 'Output a complete executable function for the requested role only.\n')
        # Concrete contrast, not generic requests for novelty. Select the
        # strongest and weakest measured same-role nodes; actual sources follow.
        role_nodes=[n for n in graph['nodes'] if n['role']==role and n['partners']]
        role_nodes.sort(key=lambda n:(-n['best_pair'],-n['observed_mean'],n['operator_id']))
        if role_nodes:
            strong,weak=role_nodes[0],role_nodes[-1]
            for tag,node in (('strong',strong),('weak',weak)):
                oid=node['operator_id']
                measurements=[{k:e[k] for k in ('destroy_id','repair_id','fitness','mean_seconds')} for e in valid_edges(graph) if oid in ids(e)]
                prompt+=f'\nComparative synthesis: {tag} operator {oid}, measured evidence {json.dumps(measurements)}. Source (native methods are reference only):\n'+self._source(oid)+'\n'
        if role=='destroy':
            prompt+=('\nStrategy direction overrides generic geometry suggestions: preserve meaningful stochastic exploration. '
                     'Do not default to aspect ratio, sweep mismatch or bottleneck-only ranking. '
                     'Consider randomized related clusters, route segments, multi-route exchange or adaptive mixtures; '
                     'select a genuinely different mechanism when current strategies are similar. '
                     'Explain how repeated calls avoid removing the same set indefinitely.\n')
            prompt+=('\nPUBLIC INTERFACE (provided by host; do not define these classes):\n'
                     'from mrta_rect_coverage.core.models import MultiRobotSolution\n'
                     'from mrta_rect_coverage.llm.operator_evolution.protocols import DestroyResult\n'
                     'def destroy(solution, context, rng):\n'
                     '    # implement all removal decisions here\n'
                     '    return DestroyResult(partial_solution=MultiRobotSolution(routes=routes), removed_tasks=removed, note="...")\n')
        else:
            prompt+=('\nEfficiency: avoid repeated insertion pricing for unchanged routes within an insertion step; '
                     'reuse exact costs when valid and update affected routes only. Avoid an exhaustive extra search inside repair. '
                     'Compare projected makespan with all unchanged robots.\n'
                     'PUBLIC INTERFACE (provided by host; do not define these classes):\n'
                     'from mrta_rect_coverage.core.models import MultiRobotSolution\n'
                     'from mrta_rect_coverage.llm.operator_evolution.protocols import RepairResult\n'
                     'def repair(partial_solution, unassigned_tasks, context, rng):\n'
                     '    # implement all insertion decisions here\n'
                     '    return RepairResult(solution=MultiRobotSolution(routes=routes), note="...")\n')
        if action=='reflective_redesign':
            prompt+='\nRedesign the weak parent mechanism using the contrast above; change the search decisions, not only constants.\n'
        elif action=='diversity_injection':
            prompt+='\nInject a different search family from the active descriptions, retaining a stochastic exploration path.\n'
        elif action=='efficiency_improvement':
            prompt+='\nImprove the selected slow, high-quality parent; preserve its useful decision mechanism while reducing repeated pricing and allocations.\n'
        if feedback:prompt+='\nCorrect the previous execution or response error (not a request to change the other role):\n'+feedback
        return prompt

    def _checkpoint(self, generation):
        save(self.output/'requests.json',self.requests)
        save(self.output/'rollout_archive.json',list(self.evaluator.records.values()))
        save(self.output/'population_working.json',self.pop.to_dict())

    def _generate(self, role, action, generation, parents, anchor, graph, partners):
        from .candidate_security import validate_candidate_source, code_sha256
        from ...experiments.direct_dr_evolution_v1 import _parse_direct_raw_response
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
                try:
                    drafts=_parse_direct_raw_response(raw,role,call) if raw.is_file() else []
                except (ValueError,SyntaxError) as exc:
                    feedback=f'{type(exc).__name__}: {exc}\nRaw response:\n'+raw.read_text(encoding='utf-8')[:8000]
                    req.update(status='parse_error',error=feedback);self._checkpoint(generation);continue
            if not drafts:
                feedback='No parsed program. Return the exact JSON output format.'
                if raw.is_file():feedback+='\n'+raw.read_text(encoding='utf-8')[:8000]
                req.update(status='empty_response',error=feedback);self._checkpoint(generation);continue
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

    def _snapshot(self, generation, graph, action, children):
        data=dict(generation=generation,action=action,children=children,active={k:list(v) for k,v in self.pop.active.items()},
                  best_pair=valid_edges(graph)[0],provider_calls=len(self.requests),
                  measured_pairs=len(self.evaluator.records))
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
                initial_children=[]
                for role in ('destroy','repair'):
                    opposite='repair' if role=='destroy' else 'destroy'
                    for action in ('seeded','de_novo'):
                        best=valid_edges(graph)[0]
                        parent='D1' if role=='destroy' else 'R1'
                        anchor=ids(best)[1 if role=='destroy' else 0]
                        child=self._generate(role,action,0,[parent] if action=='seeded' else [],anchor,graph,list(self.pop.active[opposite]))
                        if child:
                            self.pop.set_active(role,[*self.pop.active[role],child]);initial_children.append(child)
                        graph=self.evaluator.graph(self.pop.active['destroy'],self.pop.active['repair'])
                self._snapshot(0,graph,'initialize',initial_children)
                start_generation=1
            actions=('single_side_refine','homogeneous_crossover','reflective_redesign','joint_crossover','efficiency_diversity')
            for generation in range(start_generation,self.config['upper_generations']+1):
                action=actions[(generation-1)%len(actions)]
                before={k:list(v) for k,v in self.pop.active.items()};children={}
                elite=valid_edges(graph)[0];comp=complementary_edge(graph)
                joint_edges=[elite]
                if action=='joint_crossover':
                    other=comp if comp and ids(comp)!=ids(elite) else next((e for e in valid_edges(graph) if ids(e)!=ids(elite)),None)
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
                        edge=comp or elite;parents=[ids(edge)[index]];anchor=ids(edge)[1-index]
                    else:
                        parent=select_parent(graph,role,self.rng);parents=[parent];anchor=anchor_for(graph,parent,role)
                        if action=='homogeneous_crossover':
                            second=select_parent(graph,role,self.rng,exclude=parents)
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
                expanded=self.evaluator.graph(ds,rs)
                selected=select_survivors(expanded,self.pop.capacity_per_role,self.config.get('selection_cost_penalty',.005))
                for role,members in selected.items():self.pop.set_active(role,members)
                graph=self.evaluator.graph(self.pop.active['destroy'],self.pop.active['repair'])
                for oid in list(self.evaluator.workers):
                    if oid not in self.pop.active[self.pop.records[oid].role]:self.evaluator.close_operator(oid)
                self._snapshot(generation,graph,action,list(children.values()))
            portfolio=select_portfolio(graph,self.config['portfolio_max_edges'],self.config.get('selection_cost_penalty',.005),self.config.get('portfolio_min_edges',4))
            library=dict(schema='rrce_operator_library_v1',population=self.pop.to_dict(),graph=graph,portfolio=portfolio,
                         selection_policy='episode and partner coverage; soft log2 runtime cost; sparse deployment',
                         generated_deployed_count=len({oid for edge in portfolio for oid in edge['pair'] if self.pop.records[oid].origin!='manual'}),
                         discovery_config=self.config,provider_calls=len(self.requests),generations=self.generations,
                         discovery_seconds=perf_counter()-self.started,
                         discovery_time_scope='resume segment only; prior discovery time unavailable' if resume else 'complete discovery',
                         resumed_from_generation=self.resume_generation,
                         provider_error_calls=sum(r.get('status')=='provider_error' for r in self.requests),
                         generated_active_count=sum(self.pop.records[i].origin!='manual' for members in self.pop.active.values() for i in members),
                         evaluation_scope='development only; no LS; fixed move budget; generated timeout remains bounded')
            save(self.output/'library.json',library)
            save(self.output/'discovery_summary.json',dict(
                upper_generations=self.config['upper_generations'], upper_lns_iterations=self.config['upper_lns_iterations'],
                active=library['population']['active'], generated_active_count=library['generated_active_count'],
                generated_deployed_count=library['generated_deployed_count'],
                selection_policy=library['selection_policy'],
                provider_calls=library['provider_calls'], max_controller_calls=(4+2*self.config['upper_generations'])*(1+self.config['max_self_debug_per_slot']),
                valid_pairs=sum(r['valid'] for r in self.evaluator.records.values()), measured_pairs=len(self.evaluator.records),
                completed_moves=sum(r.get('completed_moves',0) for r in self.evaluator.records.values()),
                generations=self.generations, portfolio=portfolio, discovery_seconds=library['discovery_seconds'],
                discovery_time_scope=library['discovery_time_scope'], resumed_from_generation=self.resume_generation,
                provider_error_calls=library['provider_error_calls'],
                note='Development-only discovery; final timed performance not inferred from rollout fitness.'))
            return library
