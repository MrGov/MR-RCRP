"""Direct D/R operator context for the RRCE Direct D/R v1 pilot."""
from __future__ import annotations

from dataclasses import dataclass
from typing import List

from ...core.incremental_route import RouteIncrementalEvaluator
from ...core.models import Instance


@dataclass
class DirectRepairContext:
    """Repair context with the project's exact incremental insertion pricer.

    The pricer is a fresh, cache-light RouteIncrementalEvaluator built by the
    host for each Repair call. It exposes:
      - insertion_costs(route, task_id): exact cost for every insertion slot
      - best_insertion(route, task_id): exact best (position, route_cost)
      - route_cost(route): exact route cost

    This object is data-only and pickleable for the existing persistent worker.
    """

    instance: Instance
    per_robot_costs: List[float]
    route_costs_makespan: float
    bottleneck_route_id: int
    insertion_pricer: RouteIncrementalEvaluator
