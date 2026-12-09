"""RRCE v1.5: one single-incumbent search kernel for discovery and deployment.

The existing native ALNS operators, Direct D/R executor adapters, exact Route-DP,
Priced LS, SA and PairPortfolioSolver roulette/reward updates are reused. Only
this loop controls the complete search move, so the two layers cannot drift in
initialization, feasibility, LS, acceptance or destroy-intensity semantics.
"""
from __future__ import annotations

import math
from time import perf_counter

from ..core.models import MultiRobotSolution
from .alns_solver import ALNSConfig
from .pair_portfolio import PairPortfolioSolver
from .direct_operator_solver import DirectDROperatorSolver
from .rrce_destroy_intensity import DestroyIntensityPolicy, DestroyIntensityState
from .search_budget import SearchBudgetExhausted


def clone(solution):
    return MultiRobotSolution(routes=[list(route) for route in solution.routes])


def retained(solution, removed):
    removed = set(removed)
    return [[t for t in route if t not in removed] for route in solution.routes]


def make_config(config, seed, *, iterations=None, seconds=None):
    if (iterations is None) == (seconds is None):
        raise ValueError('Specify exactly one search stopping rule')
    if iterations is not None and (type(iterations) is not int or iterations < 1):
        raise ValueError('A positive move count is required')
    return ALNSConfig.enhanced(
        iterations=iterations, max_runtime_seconds=seconds,
        random_seed=seed, destroy_fraction=config['destroy_fraction'],
        priced_local_search=True,
        local_search_max_iterations=config['lower_ls_max_iterations'],
        segment_length=10, reaction_factor=.2,
        acceptance='simulated_annealing', cooling_schedule='progress',
        weight_update='segment',
    )


class RRCEPairSolver(PairPortfolioSolver):
    """Single incumbent, with the established Direct D/R public interfaces.

    Reuse the two adapter methods directly. They depend on ALNSSolver services,
    not on population state. No PopulationPairSolver is instantiated here.
    """
    _wrap_external_destroy = DirectDROperatorSolver._wrap_external_destroy
    _wrap_external_repair = DirectDROperatorSolver._wrap_external_repair

    def __init__(self, *args, intensity_policy, **kwargs):
        super().__init__(*args, **kwargs)
        self.intensity_policy = intensity_policy

    def solve(self, *, capture_history=True):
        """Return serializable search evidence; one fresh solver per run.

        Exactly one D/R/LS/SA cycle is one completed move. A time deadline is
        checked only between moves. A failed candidate is recorded and the run
        marked invalid; a fallback never receives credit or enters a ranking.
        """
        if not self.pairs:
            raise ValueError('Call set_pairs before solve')
        cfg = self.config
        if (cfg.iterations is None) == (cfg.max_runtime_seconds is None):
            raise ValueError('Choose iterations OR time, not both')
        if (not cfg.priced_local_search or cfg.acceptance != 'simulated_annealing'
                or cfg.cooling_schedule != 'progress' or cfg.weight_update != 'segment'
                or cfg.iteration_cost_penalty or cfg.cost_aware_selection
                or cfg.decision_driven_selection or cfg.decision_audit):
            raise ValueError('RRCE requires its common SA/segment/Priced LS configuration')
        if self.fallback_events or any(r['calls'] for r in self.deployment_stats.values()):
            raise ValueError('Use a fresh solver for each independent run')
        self.insertion_pricer.clear_cache()
        current = clone(self.initial_solution)
        if not self._is_valid_full_solution(current):
            raise ValueError('Invalid common initial solution')
        evaluation = self.solution_evaluator.evaluate(current)
        initial = evaluation.makespan
        if not math.isfinite(initial) or initial <= 0:
            raise ValueError('Invalid initial makespan')
        initial_routes = clone(current).routes
        best = initial
        best_eval = evaluation
        best_solution = clone(current)
        initial_temperature = self._initial_temperature(initial)
        intensity = DestroyIntensityState(self.intensity_policy)
        best_history = [initial]
        pre_ls_best_history = [initial]
        requested_counts, removed_counts = [], []
        history, intensity_history = [], []
        phase_times = dict(destroy_execution_seconds=0., partial_evaluation_seconds=0.,
                           repair_execution_seconds=0., pre_ls_evaluation_seconds=0.,
                           local_search_seconds=0.)
        accepted = improvements = attempted = completed = 0
        last_best_seconds = 0.
        failure = None
        recent_best = [initial]
        mode = 'iterations' if cfg.iterations is not None else 'time'
        start = perf_counter()
        while True:
            elapsed = perf_counter() - start
            if mode == 'iterations' and completed >= cfg.iterations:
                break
            if mode == 'time' and elapsed >= cfg.max_runtime_seconds:
                break
            attempted += 1
            before_stagnation = intensity.stagnation_moves
            requested = intensity.count(self.instance.task_count)
            requested_counts.append(requested)
            temperature = self._progress_temperature(initial_temperature, elapsed, completed)
            # Keep the original host PairPortfolioSolver selection implementation:
            # untried pairs, 10% uniform exploration, then weighted roulette.
            context = self._build_context(best_eval, evaluation, recent_best)
            d, r, _ = self._select_operators(context)
            pair_key = self.key((d, r))
            previous = evaluation.makespan
            fallback_start = len(self.fallback_events)
            try:
                t = perf_counter()
                partial, removed = self.destroy_ops[d](clone(current), evaluation, requested)
                destroy_s = perf_counter() - t
                phase_times['destroy_execution_seconds'] += destroy_s
                if len(self.fallback_events) != fallback_start:
                    failure = dict(self.fallback_events[-1])
                elif (not self._is_valid_destroy_partition(current, partial, removed)
                      or not 1 <= len(removed) <= requested
                      or (d in self.frozen_destroy_ops and len(removed) != requested)
                      or partial.routes != retained(current, removed)):
                    failure = dict(operator_name=d, execution_status='invalid_solution',
                                   reason='Destroy partition/retained-order/count contract')
                if failure is not None:
                    break
                removed_counts.append(len(removed))
                t = perf_counter()
                partial_eval = self.solution_evaluator.evaluate_partial(partial)
                phase_times['partial_evaluation_seconds'] += perf_counter() - t
                partial_routes = clone(partial).routes
                t = perf_counter()
                repaired = self.repair_ops[r](clone(partial), list(removed), partial_eval)
                repair_s = perf_counter() - t
                phase_times['repair_execution_seconds'] += repair_s
                if len(self.fallback_events) != fallback_start:
                    failure = dict(self.fallback_events[-1])
                elif not self._is_valid_full_solution(repaired) or retained(repaired, removed) != partial_routes:
                    failure = dict(operator_name=r, execution_status='invalid_solution',
                                   reason='Repair completeness/retained-order contract')
                if failure is not None:
                    break
                t = perf_counter()
                pre = self.solution_evaluator.evaluate(repaired).makespan
                phase_times['pre_ls_evaluation_seconds'] += perf_counter() - t
                t = perf_counter()
                candidate, candidate_eval = self._run_local_search(
                    repaired, max_iterations=cfg.local_search_max_iterations)
                phase_times['local_search_seconds'] += perf_counter() - t
                if not self._is_valid_full_solution(candidate):
                    raise RuntimeError('Host local search returned an invalid solution')
                value = candidate_eval.makespan
                if not math.isfinite(pre) or not math.isfinite(value) or min(pre, value) <= 0:
                    raise RuntimeError('Host returned an invalid makespan')
                if value > pre + 1e-7:
                    raise RuntimeError('Priced LS worsened its input')
            except SearchBudgetExhausted as exc:
                failure = dict(execution_status='structural_budget', reason=str(exc))
                break
            take, reason = self._accept(evaluation, candidate_eval, temperature)
            if take:
                current, evaluation = candidate, candidate_eval
                accepted += 1
            improved = value + 1e-9 < best
            if improved:
                best, best_solution = value, clone(candidate)
                best_eval = candidate_eval
                improvements += 1
                last_best_seconds = perf_counter() - start
            reward = 8. if improved else 3. if take and value + 1e-9 < previous else 1. if take else 0.
            self._record_operator_time('destroy', d, destroy_s)
            self._record_operator_time('repair', r, repair_s)
            # The existing portfolio implementation credits the complete edge
            # once on the repair callback; member weights are not learned.
            self._update_operator_stats('destroy', d, reward)
            self._update_operator_stats('repair', r, reward)
            completed += 1
            if completed % cfg.segment_length == 0:
                self._update_weights()
            intensity.observe(improved)
            best_history.append(best)
            pre_ls_best_history.append(min(pre_ls_best_history[-1], pre))
            recent_best = best_history[-20:]
            if capture_history:
                intensity_row = dict(iteration=completed, stagnation_before=before_stagnation,
                                     stagnation_after=intensity.stagnation_moves,
                                     fraction=self.intensity_policy.fraction(before_stagnation),
                                     requested_count=requested, removed_count=len(removed))
                intensity_history.append(intensity_row)
                history.append(dict(iteration=completed, destroy=d, repair=r, phase='portfolio',
                                    selection_action=pair_key, accepted=take, accept_reason=reason,
                                    previous_makespan=previous, current_makespan=evaluation.makespan,
                                    pre_ls_makespan=pre, candidate_makespan=value,
                                    candidate_delta=value-previous, ls_gain=pre-value,
                                    best_makespan=best, best_pre_ls_makespan=pre_ls_best_history[-1],
                                    temperature=temperature, score_raw=reward, score_effective=reward,
                                    pair_reward=reward, fallback_used=False,
                                    reward_attribution={'pair':pair_key,'members':'not_attributed'},
                                    requested_remove_count=requested, actual_removed_count=len(removed),
                                    elapsed_seconds=perf_counter()-start))
        runtime = perf_counter() - start
        if failure is not None:
            failure.setdefault('reason', failure.get('fallback_reason', 'Search move failed'))
        reached = (completed == cfg.iterations if mode == 'iterations'
                   else runtime >= cfg.max_runtime_seconds and completed > 0)
        valid = failure is None and reached and not self.fallback_events
        return dict(valid=valid, iterations_attempted=attempted, iterations_completed=completed,
                    incomplete_iterations=attempted-completed,
                    termination_reason=mode if valid else 'candidate_failure' if failure else 'no_complete_move',
                    initial_makespan=initial, initial_routes=initial_routes,
                    makespan=best if valid else None, best_feasible_makespan=best,
                    gain=(initial-best)/initial if valid else None,
                    best_routes=best_solution.routes, best_history=best_history,
                    best_pre_ls_makespan=pre_ls_best_history[-1],
                    pre_ls_gain=(initial-pre_ls_best_history[-1])/initial if valid else None,
                    pre_ls_best_history=pre_ls_best_history,
                    requested_remove_counts=requested_counts, removed_counts=removed_counts,
                    accepted=accepted, global_improvements=improvements,
                    time_to_best_seconds=last_best_seconds, seconds=runtime, runtime_seconds=runtime,
                    failure=failure, error=failure.get('reason') if failure else None,
                    fallback_events=list(self.fallback_events),
                    generated_execution=self.generated_operator_execution,
                    timing_breakdown_seconds={**phase_times,'search_wall_seconds':runtime},
                    history=history, destroy_intensity_history=intensity_history,
                    pair_stats={key:{**{k:v for k,v in stat.items() if k!='accepted'},
                                     'positive_reward_count':stat['accepted']}
                                for key,stat in self.deployment_stats.items()},
                    pair_weights_final=dict(self.pair_weights))
