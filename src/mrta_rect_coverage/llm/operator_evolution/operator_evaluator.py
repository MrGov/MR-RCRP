"""Fixed-iteration single-trajectory LNS and measured D/R compatibility.

No history-file dependency and no local search in upper-level evaluation.
The native solver supplies D/R, exact DP, insertion pricing and SA acceptance.
"""
from __future__ import annotations

from contextlib import ExitStack
from itertools import product
import math
from statistics import mean
from time import perf_counter


def clone(solution):
    from ...core.models import MultiRobotSolution
    return MultiRobotSolution(routes=[list(r) for r in solution.routes])


def retained(solution, removed):
    removed = set(removed)
    return [[t for t in route if t not in removed] for route in solution.routes]


def rollout(solver, pair, iterations, *, exact_destroy=True):
    """One fixed-pair LNS episode. Count attempted moves, not improvements.

    A failed generated operation invalidates the episode immediately. Its
    fallback is not credited. No extra moves, LS or wall-clock stop.
    """
    d, r = pair
    current = clone(solver.initial_solution)
    evaluation = solver.solution_evaluator.evaluate(current)
    initial = evaluation.makespan
    best, best_solution = initial, clone(current)
    if not math.isfinite(initial) or initial <= 0 or not solver._is_valid_full_solution(current):
        raise ValueError('Invalid initial solution')
    initial_temperature = solver._initial_temperature(initial)
    remove_count = max(1, int(solver.config.destroy_fraction * solver.instance.task_count))
    initial_routes = [list(r) for r in current.routes]
    history = [initial]
    removed_counts = []
    accepted = improvements = 0
    start = perf_counter()
    error = None
    failure = None
    for step in range(iterations):
        fallback_start = len(solver.fallback_events)
        partial, removed = solver.destroy_ops[d](clone(current), evaluation, remove_count)
        if len(solver.fallback_events) != fallback_start:
            failure = solver.fallback_events[-1]
        elif (not solver._is_valid_destroy_partition(current, partial, removed)
              or not 1 <= len(removed) <= remove_count
              or (exact_destroy and len(removed) != remove_count)
              or partial.routes != retained(current, removed)):
            failure = dict(operator_name=d, execution_status='invalid_solution', reason='Destroy partition/retained-order/count contract')
        if failure:
            error = failure.get('reason','Destroy failed'); break
        removed_counts.append(len(removed))
        partial_eval = solver.solution_evaluator.evaluate_partial(partial)
        partial_routes = [list(x) for x in partial.routes]
        child = solver.repair_ops[r](clone(partial), list(removed), partial_eval)
        if len(solver.fallback_events) != fallback_start:
            failure = solver.fallback_events[-1]
        elif not solver._is_valid_full_solution(child) or retained(child, removed) != partial_routes:
            failure = dict(operator_name=r, execution_status='invalid_solution', reason='Repair completeness/retained-order contract')
        if failure:
            error = failure.get('reason','Repair failed'); break
        candidate = solver.solution_evaluator.evaluate(child)
        if not math.isfinite(candidate.makespan) or candidate.makespan <= 0:
            raise ValueError('Host returned invalid objective')
        temperature = solver._progress_temperature(initial_temperature, 0., step)
        take, _ = solver._accept(evaluation, candidate, temperature)
        if take:
            current, evaluation = child, candidate
            accepted += 1
        if candidate.makespan < best:
            best, best_solution = candidate.makespan, clone(child)
            improvements += 1
        history.append(best)
    valid = failure is None and len(history) == iterations + 1
    return dict(valid=valid, iterations_attempted=(step+1 if iterations else 0),
                iterations_completed=len(history)-1, initial_makespan=initial,
                makespan=best if valid else None,
                gain=(initial-best)/initial if valid else None,
                best_routes=best_solution.routes if valid else None,
                initial_routes=initial_routes, best_history=history, removed_counts=removed_counts,
                accepted=accepted, global_improvements=improvements,
                seconds=perf_counter()-start, failure=failure, error=error,
                generated_execution=solver.generated_operator_execution)


class PairEvaluator:
    """Evaluate only missing edges on one common instance/seed panel per run."""
    def __init__(self, instances, config, output, population, stack):
        self.instances, self.config, self.output = instances, config, output
        self.population, self.stack = population, stack
        self.workers = {}
        self.records = {}
        self.initial_routes = {}

    def evaluate(self, pair):
        pair=tuple(pair)
        if pair in self.records:
            return self.records[pair]
        from ...heuristics.alns_solver import ALNSConfig
        from ...heuristics.direct_operator_solver import DirectDROperatorSolver
        rows=[]
        for iid,instance in self.instances.items():
            for seed in self.config['seeds']:
                cfg=ALNSConfig.enhanced(iterations=self.config['upper_lns_iterations'], max_runtime_seconds=None,
                     random_seed=seed, destroy_fraction=self.config['destroy_fraction'], priced_local_search=False)
                solver=DirectDROperatorSolver(instance, constructor='spatial_sort',config=cfg,population_size=1,
                       diversity_weight=.15, quality_gap=.12, acceptance_mode='sa')
                names=self.population.attach_pairs(solver,[pair],self.output,self.stack,
                        self.config['candidate_timeout_ms'],evaluation=True,proxies=self.workers)
                row=rollout(solver,names[0],self.config['upper_lns_iterations'],
                            exact_destroy=self.population.records[pair[0]].origin!='manual')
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
             episode_seconds=[row['seconds'] for row in evidence.get('episodes',[]) if row.get('gain') is not None] if score is not None else []))
    nodes=[]
    for ids,index,role in ((ds,0,'destroy'),(rs,1,'repair')):
        for oid in ids:
            values=[v for p,v in scores.items() if p[index]==oid]
            nodes.append(dict(operator_id=oid,role=role,partners=len(values),
                  observed_mean=mean(values) if values else None,best_pair=max(values) if values else None,
                  balanced_mean=(dm if index==0 else rm).get(oid)))
    return dict(destroy=ds,repair=rs,complete_rectangle=complete,nodes=nodes,edges=edges,
                fitness='mean relative best-so-far improvement after fixed LNS moves; no LS',
                interaction='two-way residual on valid complete rectangle; unknown otherwise')
