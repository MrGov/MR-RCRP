"""Population LNS adapter for complete generated Destroy/Repair programs."""
from __future__ import annotations

import random

from ..core.incremental_route import RouteIncrementalEvaluator
from ..core.models import MultiRobotSolution
from ..llm.operator_evolution.direct_protocols import DirectRepairContext
from .population_alns import PopulationPairSolver


def _preserves_retained_routes(full, partial, removed):
    """After filtering removed tasks, each robot's retained sequence must match."""
    removed_set = set(removed)
    return [[task for task in route if task not in removed_set]
            for route in full.routes] == partial.routes


class DirectDROperatorSolver(PopulationPairSolver):
    """Population solver using full D/R functions and exact Repair pricing."""

    def _wrap_external_destroy(self, external_fn, operator_name: str):
        def wrapped(solution, evaluation, remove_count):
            from ..llm.operator_evolution.protocols import DestroyContext

            context = DestroyContext(
                instance=self.instance,
                per_robot_costs=list(evaluation.per_robot_costs),
                route_costs_makespan=evaluation.makespan,
                remove_count=remove_count,
            )
            candidate_rng = random.Random(self.rng.getrandbits(64))
            outcome = self._execute_external(
                external_fn,
                (
                    MultiRobotSolution(routes=[list(route) for route in solution.routes]),
                    context,
                    candidate_rng,
                ),
            )
            if outcome.status != "success":
                self._record_execution_fallback("destroy", operator_name, outcome)
                return self._random_destroy(solution, evaluation, remove_count)

            self.generated_route_dp_calls += outcome.route_dp_calls
            self.generated_route_dp_cache_misses += outcome.route_dp_cache_misses
            try:
                partial = outcome.result.partial_solution
                removed = list(outcome.result.removed_tasks)
            except Exception as exc:
                self._record_fallback(
                    "destroy", operator_name, "contract_validation",
                    f"invalid destroy result: {type(exc).__name__}: {exc}",
                    execution_status="invalid_result", outcome=outcome,
                )
                return self._random_destroy(solution, evaluation, remove_count)

            if (
                len(removed) != min(remove_count, self.instance.task_count)
                or not self._is_valid_destroy_partition(solution, partial, removed)
                or not _preserves_retained_routes(solution, partial, removed)
            ):
                self._record_fallback(
                    "destroy", operator_name, "contract_validation",
                    "destroy returned an inconsistent partition or changed retained membership/order",
                    execution_status="invalid_solution", outcome=outcome,
                )
                return self._random_destroy(solution, evaluation, remove_count)
            return partial, removed

        return wrapped

    def _wrap_external_repair(self, external_fn, operator_name: str):
        def wrapped(partial_solution, removed_tasks, partial_eval):
            bottleneck = 0
            if partial_eval.per_robot_costs:
                bottleneck = max(
                    range(len(partial_eval.per_robot_costs)),
                    key=partial_eval.per_robot_costs.__getitem__,
                )
            pricing = RouteIncrementalEvaluator(
                self.cost_matrix,
                self.states_by_task,
                cache_limit=64,
            )
            context = DirectRepairContext(
                instance=self.instance,
                per_robot_costs=list(partial_eval.per_robot_costs),
                route_costs_makespan=partial_eval.makespan,
                bottleneck_route_id=int(bottleneck),
                insertion_pricer=pricing,
            )
            candidate_rng = random.Random(self.rng.getrandbits(64))
            outcome = self._execute_external(
                external_fn,
                (
                    MultiRobotSolution(routes=[list(route) for route in partial_solution.routes]),
                    list(removed_tasks),
                    context,
                    candidate_rng,
                ),
            )
            if outcome.status != "success":
                self._record_execution_fallback("repair", operator_name, outcome)
                return self._greedy_insertion(partial_solution, removed_tasks, partial_eval)

            self.generated_route_dp_calls += outcome.route_dp_calls
            self.generated_route_dp_cache_misses += outcome.route_dp_cache_misses
            try:
                repaired = outcome.result.solution
            except Exception as exc:
                self._record_fallback(
                    "repair", operator_name, "contract_validation",
                    f"invalid repair result: {type(exc).__name__}: {exc}",
                    execution_status="invalid_result", outcome=outcome,
                )
                return self._greedy_insertion(partial_solution, removed_tasks, partial_eval)

            if (not self._is_valid_full_solution(repaired)
                    or not _preserves_retained_routes(repaired, partial_solution, removed_tasks)):
                self._record_fallback(
                    "repair", operator_name, "contract_validation",
                    "repair returned an invalid solution or changed retained membership/order",
                    execution_status="invalid_solution", outcome=outcome,
                )
                return self._greedy_insertion(partial_solution, removed_tasks, partial_eval)
            return repaired

        return wrapped
