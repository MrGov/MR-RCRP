"""Trusted adapter from LLM score functions to structural search actions."""
from __future__ import annotations

import ast
import inspect
import math

from .candidate_security import validate_candidate_source


SCORE_SIGNATURES = {
    "score_destroy_candidate": ("candidate", "context"),
    "score_repair_option": ("option", "branch_context", "global_context"),
}


def _checked_score(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Policy score must be a finite int or float (not bool)")
    return value


def _destroy_actions(features, score):
    costs = tuple(features["costs"])
    tasks = features["tasks"]
    target = min(features["remove_count"], features["remove_limit"], len(tasks))
    context = dict(costs=costs, makespan=max(costs), total=sum(costs),
                   remove_count=target, remove_limit=features["remove_limit"])
    # Singleton costs and window costs are already exact; never sum release prices.
    candidates = []
    for route in features["routes"]:
        for task in route:
            info = tasks[str(task)]
            cc = list(costs)
            cc[info["robot"]] -= info["released"]
            candidates.append((info["robot"], (task,), info["released"], cc))
    for w in features["windows"]:
        if len(w["tasks"]) <= target:
            candidates.append((w["robot"], tuple(w["tasks"]), w["released"], w["costs"]))

    ranked = []
    for robot, ids, released, cc in candidates:
        infos = [tasks[str(t)] for t in ids]
        row = dict(kind="single" if len(ids) == 1 else "window", tasks=ids,
                   robot=robot, size=len(ids), position=infos[0]["position"],
                   released=released, makespan=max(cc), total=sum(cc),
                   processing=sum(x["processing"] for x in infos),
                   min_processing=sum(x["min_processing"] for x in infos),
                   incoming=infos[0]["incoming"], entry=tuple(infos[0]["entry"]),
                   exit=tuple(infos[-1]["exit"]))
        ranked.append((_checked_score(score(row, dict(context))), ids))
    # Stable ties use host enumeration order; no fabricated task or fallback action.
    ranked.sort(key=lambda item: item[0], reverse=True)
    chosen, seen = [], set()
    for _, ids in ranked:
        if len(chosen) + len(ids) <= target and seen.isdisjoint(ids):
            chosen.extend(ids)
            seen.update(ids)
            if len(chosen) == target:
                break
    if not chosen or len(chosen) != target:
        raise ValueError("Cannot construct a complete legal destroy action")
    return chosen


def _repair_actions(features, score):
    branches = features["branches"]
    global_context = dict(depth=features["depth"], width=features["width"],
                          prices_remaining=features["prices_remaining"], branch_count=len(branches))
    ranked = []
    for bi, branch in enumerate(branches):
        costs = tuple(branch["costs"])
        context = dict(costs=costs, makespan=max(costs), total=sum(costs),
                       remaining_count=len(branch["remaining"]), branch=bi)
        # Two best options per task, in one pass, with lexicographic cost order.
        best_two = {}
        for o in branch["options"]:
            price = (o["makespan"], o["total"])
            first, second = best_two.get(o["task"], (None, None))
            if first is None or price < first:
                first, second = price, first
            elif second is None or price < second:
                second = price
            best_two[o["task"]] = (first, second)
        for o in branch["options"]:
            first, second = best_two[o["task"]]
            second = first if second is None else second
            row = dict(o, delta_cost=o["cost"] - costs[o["robot"]],
                       delta_makespan=o["makespan"] - context["makespan"],
                       best_makespan=first[0], best_total=first[1],
                       regret_makespan=second[0] - first[0],
                       regret_total=second[1] - first[1],
                       route_length=len(branch["routes"][o["robot"]]))
            value = _checked_score(score(row, dict(context), dict(global_context)))
            # Construct actions from the original offered option, not the scorer's copy.
            action = dict(branch=bi, task=o["task"], robot=o["robot"], position=o["position"])
            ranked.append((value, o["makespan"], o["total"], action))
    ranked.sort(key=lambda item: (-item[0], item[1], item[2]))
    result = [item[3] for item in ranked[:features["width"]]]
    if not result:
        raise ValueError("No offered repair action")
    return result


def assemble_score_source(source):
    """Append trusted code; never execute generated code in the controller."""
    helpers = (_checked_score, _destroy_actions, _repair_actions)
    return (source.rstrip() + "\n\nimport math\n\n"
            + "\n\n".join(inspect.getsource(fn).rstrip() for fn in helpers)
            + '''\n\ndef search_step(features, rng):
    if features["phase"] == "destroy":
        return _destroy_actions(features, score_destroy_candidate)
    if features["phase"] == "repair":
        return _repair_actions(features, score_repair_option)
    raise ValueError("Unknown structural phase")
''')


def validate_score_source(source):
    """Check both score interfaces and all existing structural security rules."""
    tree = ast.parse(source)
    seen = set()
    for node in tree.body:
        if (isinstance(node, ast.Import) and len(node.names) == 1
                and node.names[0].name == "math" and node.names[0].asname is None):
            continue
        if not isinstance(node, ast.FunctionDef) or node.name not in SCORE_SIGNATURES:
            raise ValueError("Only the two score functions and optional 'import math' are allowed")
        args = node.args
        if (node.name in seen or tuple(a.arg for a in args.args) != SCORE_SIGNATURES[node.name]
                or args.posonlyargs or args.vararg or args.kwarg or args.kwonlyargs
                or args.defaults or node.decorator_list or node.returns is not None
                or any(a.annotation is not None for a in args.args)
                or getattr(node, "type_params", [])):
            raise ValueError(f"Invalid signature or duplicate function: {node.name}")
        seen.add(node.name)
    if seen != set(SCORE_SIGNATURES):
        raise ValueError(f"Missing score functions: {sorted(set(SCORE_SIGNATURES) - seen)}")
    if any(isinstance(n, (ast.Global, ast.Nonlocal)) for n in ast.walk(tree)):
        raise ValueError("Global/nonlocal mutation is not allowed")
    assembled = assemble_score_source(source)
    validate_candidate_source(assembled, "structural")
    compile(assembled, "<structural_candidate>", "exec")
    return tree
