"""Prompt builders and executable manual seeds for Direct D/R evolution."""
from __future__ import annotations

from . import common


MANUAL_DESTROY_SEED = r"""
from mrta_rect_coverage.core.models import MultiRobotSolution
from mrta_rect_coverage.llm.operator_evolution.protocols import DestroyResult

def destroy(solution, context, rng) -> DestroyResult:
    routes = [list(route) for route in solution.routes]
    if not routes or not context.per_robot_costs:
        return DestroyResult(
            partial_solution=MultiRobotSolution(routes=routes),
            removed_tasks=[],
            note="empty_solution",
        )

    bottleneck = max(
        range(len(context.per_robot_costs)),
        key=lambda i: context.per_robot_costs[i],
    )
    candidates = list(routes[bottleneck])
    rng.shuffle(candidates)
    removed = candidates[:context.remove_count]
    if len(removed) < context.remove_count:
        remaining = [
            task_id
            for robot_idx, route in enumerate(routes)
            if robot_idx != bottleneck
            for task_id in route
        ]
        rng.shuffle(remaining)
        removed.extend(remaining[:context.remove_count - len(removed)])

    removed_set = set(removed)
    partial = MultiRobotSolution(
        routes=[
            [task_id for task_id in route if task_id not in removed_set]
            for route in routes
        ]
    )
    return DestroyResult(
        partial_solution=partial,
        removed_tasks=removed,
        note="manual_bottleneck_route_destroy",
    )
"""


MANUAL_REPAIR_SEED = r"""
from mrta_rect_coverage.core.models import MultiRobotSolution
from mrta_rect_coverage.llm.operator_evolution.protocols import RepairResult

def repair(partial_solution, unassigned_tasks, context, rng) -> RepairResult:
    routes = [list(route) for route in partial_solution.routes]
    route_costs = list(context.per_robot_costs)
    remaining = list(unassigned_tasks)

    while remaining:
        best_task = remaining[0]
        best_choice = (0, 0, float("inf"))
        best_regret = -float("inf")

        for task_id in remaining:
            choices = []
            for robot_idx, route in enumerate(routes):
                other_max = max(
                    (cost for idx, cost in enumerate(route_costs) if idx != robot_idx),
                    default=0.0,
                )
                for insert_idx, route_cost in enumerate(
                    context.insertion_pricer.insertion_costs(route, task_id)
                ):
                    choices.append((robot_idx, insert_idx, max(other_max, route_cost)))

            choices.sort(key=lambda item: item[2])
            best = choices[0]
            second = choices[1] if len(choices) > 1 else choices[0]
            regret = second[2] - best[2]
            if regret > best_regret:
                best_regret = regret
                best_task = task_id
                best_choice = best

        robot_idx, insert_idx, _ = best_choice
        routes[robot_idx].insert(insert_idx, best_task)
        route_costs[robot_idx] = context.insertion_pricer.route_cost(routes[robot_idx])
        remaining.remove(best_task)

    return RepairResult(
        solution=MultiRobotSolution(routes=routes),
        note="manual_regret_k_insertion",
    )
"""


def _base_prompt(operator_type: str, round_id: int, n: int) -> str:
    return (
        "[RRCE Direct D/R Operator Evolution]\n"
        f"Round: {round_id}\n"
        f"Operator type: {operator_type}\n"
        f"Requested candidates: {n}\n\n"
        f"{common.PROBLEM_DESCRIPTION}\n"
        f"{common.CONSTRAINTS}\n"
    )


def build_direct_destroy_prompt(
    *,
    round_id: int,
    seed_source: str | None,
    mode: str,
    n: int = 1,
) -> str:
    """Generate a complete executable Destroy function, not a score policy."""
    prompt = (
        _base_prompt("destroy", round_id, n)
        + f"{common.DESTROY_SIGNATURE}\n"
        + f"{common.DESTROY_HEURISTIC_DIRECTIONS}\n"
        + """
Direct operator contract:
- Implement the complete `destroy(solution, context, rng)` algorithm.
- `solution.routes` is a list of robot task sequences.
- `context.per_robot_costs`, `context.route_costs_makespan`,
  `context.remove_count`, and `context.instance` are available.
- `context.instance.tasks` contains TaskRegion objects with task_id,
  x_left, x_right, y_bottom, y_top, width and height.
- Remove exactly context.remove_count distinct existing task IDs.
- Preserve the relative order of all retained tasks and do not mutate input.
- Return DestroyResult(partial_solution=..., removed_tasks=..., note=...).
- Do not return scores, rankings, candidate IDs, or a search-step policy.
- Use the supplied rng for stochastic decisions; do not seed global random.
- You may define helper functions in the same source file.
"""
    )
    if seed_source:
        prompt += (
            "\nStarting implementation (modify the actual algorithm, not just "
            "the name or constants):\n```python\n"
            + seed_source.strip()
            + "\n```\n"
        )
    if mode == "de_novo":
        prompt += (
            "\nDesign a structurally different destroy mechanism. Do not copy "
            "the manual bottleneck-route removal. Explore task relatedness, "
            "route structure, coverage geometry, workload imbalance, or a "
            "combination with a clear rationale.\n"
        )
    else:
        prompt += (
            "\nUse the supplied manual implementation as a working seed. "
            "Retain its executable interface but introduce a substantive, "
            "testable change in the task-removal mechanism.\n"
        )
    prompt += (
        "\nReturn complete Python source in the required JSON array format. "
        "The code must define exactly the required `destroy` entry point. "
        "Do not output pseudocode.\n"
        + common.OUTPUT_FORMAT_JSON
    )
    return prompt


def build_direct_repair_prompt(
    *,
    round_id: int,
    seed_source: str | None,
    destroy_source: str,
    mode: str,
    n: int = 1,
) -> str:
    """Generate a complete Repair function conditioned on a concrete Destroy."""
    prompt = (
        _base_prompt("repair", round_id, n)
        + f"{common.REPAIR_SIGNATURE}\n"
        + """
Direct Repair context contract (use this contract, not older RepairContext examples):
- `partial_solution.routes` contains the retained tasks.
- `unassigned_tasks` contains exactly the tasks removed by the paired Destroy.
- `context.instance`, `context.per_robot_costs`, `context.route_costs_makespan`,
  and `context.bottleneck_route_id` are available.
- `context.insertion_pricer` is the project's RouteIncrementalEvaluator.
  `insertion_pricer.insertion_costs(route, task_id)` returns exact Route-DP
  costs for inserting task_id at every slot in route.
  `insertion_pricer.best_insertion(route, task_id)` returns (position, exact_cost).
  `insertion_pricer.route_cost(route)` returns the exact Route-DP cost of a route.
- These are exact project costs, not geometric approximations. Use them when
  comparing robot assignments and insertion positions. Do not reimplement DP.
- You control the task insertion order, robot choice, and insertion position.
- Preserve every retained task exactly once; insert every unassigned task
  exactly once. Preserve the relative order of retained tasks.
- Return RepairResult(solution=MultiRobotSolution(routes=routes), note=...).
- Use only the supplied rng for stochastic choices.
- You may define helper functions in the same source file.
"""
        + "\nPaired Destroy source (the Repair should understand the type of "
        "partial structures this operator creates):\n```python\n"
        + destroy_source.strip()
        + "\n```\n"
    )
    if seed_source:
        prompt += (
            "\nManual Repair starting implementation (modify the actual "
            "insertion strategy, not just names/constants):\n```python\n"
            + seed_source.strip()
            + "\n```\n"
        )
    if mode == "de_novo":
        prompt += (
            "\nDesign a structurally different repair mechanism from scratch. "
            "Use the paired Destroy's behavior as context, but do not assume "
            "it always removes the same tasks. Consider insertion ordering, "
            "regret, bottleneck slack, route interactions, and exact insertion "
            "costs.\n"
        )
    else:
        prompt += (
            "\nUse the manual Repair as an executable starting point, then "
            "make a substantive, testable change that is compatible with the "
            "paired Destroy.\n"
        )
    prompt += (
        "\nReturn complete Python source in the required JSON array format. "
        "The code must define exactly the required `repair` entry point. "
        "Do not output pseudocode or a score function.\n"
        + common.OUTPUT_FORMAT_JSON
    )
    return prompt
