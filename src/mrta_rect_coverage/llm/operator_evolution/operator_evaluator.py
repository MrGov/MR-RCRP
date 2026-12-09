"""Fixed-iteration pair evaluation using the exact same single-incumbent
D/R/Priced-LS/SA kernel as formal deployment. No historical run dependency.
"""
from __future__ import annotations

from itertools import product
from statistics import mean

from ...heuristics.rrce_destroy_intensity import DestroyIntensityPolicy
from ...heuristics.rrce_single_solver import RRCEPairSolver, make_config, clone, retained
from ...heuristics.rrce_initialization import (load_initializations, ensure_initialization,
                                               install_initialization)


def rollout(solver, pair, iterations):
    """Fixed pair, same production search kernel and one complete move per step."""
    if list(solver.pairs) != [tuple(pair)] or solver.config.iterations != iterations:
        raise ValueError('Upper rollout must use one fixed pair and its declared move limit')
    return solver.solve(capture_history=False)


class PairEvaluator:
    """Evaluate only missing edges on one common instance/seed panel per run."""
    def __init__(self, instances, config, output, population, stack):
        self.instances, self.config, self.output = instances, config, output
        self.population, self.stack = population, stack
        self.workers = {}
        self.records = {}
        self.initial_routes = {}
        self.initializations = load_initializations(output, config)

    def evaluate(self, pair):
        pair=tuple(pair)
        if pair in self.records:
            return self.records[pair]
        rows=[]
        for iid,instance in self.instances.items():
            initial = ensure_initialization(iid, instance, self.config, self.output, self.initializations)
            for seed in self.config['seeds']:
                cfg=make_config(self.config, seed, iterations=self.config['upper_lns_iterations'])
                solver=RRCEPairSolver(instance,constructor='spatial_sort',config=cfg,
                    intensity_policy=DestroyIntensityPolicy.from_config(self.config))
                install_initialization(solver,initial)
                names=self.population.attach_pairs(solver,[pair],self.output,self.stack,
                        self.config['candidate_timeout_ms'],evaluation=True,proxies=self.workers)
                row=rollout(solver,names[0],self.config['upper_lns_iterations'])
                # Compact upper evidence retains trajectories, pre/post-LS and costs,
                # but not redundant per-move dictionaries used for online traces.
                row.pop('history',None);row.pop('destroy_intensity_history',None)
                row.update(instance_id=iid,seed=seed)
                key=(iid,seed)
                old=self.initial_routes.setdefault(key,row['initial_routes'])
                if old!=row['initial_routes']:
                    raise ValueError(f'Initial routes differ for common episode {key}')
                rows.append(row)
                # One failed episode makes the edge ineligible. Do not spend
                # more rollout budget on the same failed pair.
                if not row['valid']:
                    break
            if not rows[-1]['valid']:
                break
        expected=len(self.instances)*len(self.config['seeds'])
        valid=len(rows)==expected and all(r['valid'] for r in rows)
        record=dict(destroy_id=pair[0],repair_id=pair[1],valid=valid,episodes=rows,
                    planned_episodes=expected,fitness=mean(r['gain'] for r in rows) if valid else None,
                    mean_seconds=mean(r['seconds'] for r in rows),
                    completed_moves=sum(r['iterations_completed'] for r in rows))
        self.records[pair]=record
        print(f"  {pair[0]}+{pair[1]}: fitness={record['fitness']} valid={valid}",flush=True)
        return record

    def close_operator(self, oid):
        proxy=self.workers.pop(oid,None)
        if proxy is not None:
            proxy.close()

    def ensure_rectangle(self, ds, rs):
        for pair in product(ds,rs):
            self.evaluate(pair)

    def graph(self, ds, rs):
        return build_rollout_graph(ds,rs,self.records)


def search_progress(row):
    """Compact executed-trajectory feedback, no new search evaluations."""
    history = row.get('best_history') or []
    if not row.get('valid') or len(history) < 2 or history[0] <= 0:
        return None
    moves = len(history) - 1
    steps = [max(1, (moves * q + 3) // 4) for q in (1, 2, 3, 4)]
    gains = [round((history[0] - history[k])/history[0], 6) for k in steps]
    last = max((k for k in range(1, len(history)) if history[k] < history[k-1]), default=0)
    counts = row.get('requested_remove_counts', [])
    return dict(instance_id=row.get('instance_id'), seed=row.get('seed'),
                steps=steps, best_gains=gains, last_improvement_step=last,
                requested_size_counts={str(k):counts.count(k) for k in sorted(set(counts))})


def build_rollout_graph(ds, rs, records):
    """Keep absolute quality and interaction separate; no zero imputation.

    All fitness values use the same instance/seed initial solutions and the
    same fixed move count. A balanced residual is only defined on a complete
    valid rectangle. For sparse/failed rectangles, report it as unknown.
    """
    ds,rs=list(ds),list(rs)
    pairs=list(product(ds,rs))
    scores={p:records[p]['fitness'] for p in pairs if p in records and records[p]['valid']}
    complete=bool(pairs) and len(scores)==len(pairs)
    grand=mean(scores.values()) if complete else None
    dm={d:mean(scores[d,r] for r in rs) for d in ds} if complete else {}
    rm={r:mean(scores[d,r] for d in ds) for r in rs} if complete else {}
    edges=[]
    for d,r in pairs:
        evidence=records.get((d,r),{})
        score=scores.get((d,r))
        edges.append(dict(destroy_id=d,repair_id=r,fitness=score,
             status='valid' if score is not None else 'failed' if evidence else 'unmeasured',
             interaction=(score-dm[d]-rm[r]+grand) if complete else None,
             mean_seconds=evidence.get('mean_seconds'),
             episodes=len(evidence.get('episodes',[])),
             episode_gains=[row['gain'] for row in evidence.get('episodes',[]) if row.get('gain') is not None] if score is not None else [],
             episode_seconds=[row['seconds'] for row in evidence.get('episodes',[]) if row.get('gain') is not None] if score is not None else [],
             search_progress=[summary for row in evidence.get('episodes',[]) if (summary:=search_progress(row)) is not None] if score is not None else []))
    nodes=[]
    for ids,index,role in ((ds,0,'destroy'),(rs,1,'repair')):
        for oid in ids:
            values=[v for p,v in scores.items() if p[index]==oid]
            nodes.append(dict(operator_id=oid,role=role,partners=len(values),
                  observed_mean=mean(values) if values else None,best_pair=max(values) if values else None,
                  balanced_mean=(dm if index==0 else rm).get(oid)))
    return dict(destroy=ds,repair=rs,complete_rectangle=complete,nodes=nodes,edges=edges,
                fitness='mean relative best-so-far makespan gain after fixed D/R/Priced LS/SA moves',
                interaction='two-way residual on valid complete rectangle; unknown otherwise')
