"""RRCE v1.5: direct-program generation and measured behavioral diversity.

The fixed-iteration evaluator uses external destroy-intensity control. Redundancy is
an empirical observation on the current common panel, not program equivalence.
"""
from __future__ import annotations

from itertools import combinations
from statistics import mean, median
import json


def pair_id(edge):
    return edge['destroy_id'], edge['repair_id']


def _valid(graph):
    return [e for e in graph['edges'] if e['status'] == 'valid']


def _vector(edge):
    return edge.get('episode_gains') or [edge['fitness']]


def crossover_partner(graph, role, parent):
    """Prefer a second parent that adds measured coverage over the first."""
    i = 0 if role == 'destroy' else 1
    edges = _valid(graph)
    base = {pair_id(e)[1-i]: _vector(e) for e in edges if pair_id(e)[i] == parent}
    choices = []
    for node in graph['nodes']:
        oid = node['operator_id']
        if node['role'] != role or oid == parent or not node['partners']:
            continue
        vals = {pair_id(e)[1-i]: _vector(e) for e in edges if pair_id(e)[i] == oid}
        common = sorted(base.keys() & vals.keys())
        delta = [max(0., b-a) for p in common if len(base[p]) == len(vals[p])
                 for a,b in zip(base[p], vals[p])]
        choices.append((mean(delta) if delta else 0., node['best_pair'], node['observed_mean'], oid))
    return max(choices)[-1] if choices else None


def joint_partner(graph, elite):
    """Prefer a genuinely different D/R pair, then complementary coverage."""
    a = pair_id(elite)
    choices = [e for e in _valid(graph) if pair_id(e) != a]
    def rank(e):
        b = pair_id(e)
        va,vb = _vector(elite),_vector(e)
        coverage = mean(max(0., y-x) for x,y in zip(va,vb)) if len(va)==len(vb) else 0.
        return (sum(x!=y for x,y in zip(a,b)), coverage, e['fitness'])
    return max(choices,key=rank) if choices else None


_TRACE_FIELDS = ('instance_id','seed','initial_routes','iterations_completed',
                 'best_history','best_routes','removed_counts','accepted','global_improvements')


def _panel_record(record):
    if not record or not record.get('valid'):
        return None
    rows = record.get('episodes', [])
    if not rows or len(rows) != record.get('planned_episodes',len(rows)):
        return None
    # Do not infer equality when old/synthetic records omit trajectory data.
    if any(not row.get('valid') or any(k not in row for k in _TRACE_FIELDS) for row in rows):
        return None
    keys=[(row['instance_id'],row['seed']) for row in rows]
    if len(keys)!=len(set(keys)):
        return None
    return {key: row for key,row in zip(keys,rows)}


def behavior_representatives(ds, rs, records, *, faster_ratio=.85, protected=('D1','R1')):
    """Use identical saved traces across ALL current opposite-role partners.

    Keep one representative per equal-trace group. Prefer the older program
    unless a younger one is materially faster on the matched episodes. The
    native reference endpoints are preserved. No extra solver calls, no
    invalidation or deletion of the original programs and measured edges.
    """
    retained = {'destroy':list(ds), 'repair':list(rs)}
    decisions = []
    # Use the full unpruned rectangle for both roles, not a shrinking panel.
    for role,members,partners,index in (('destroy',list(ds),list(rs),0),('repair',list(rs),list(ds),1)):
        signatures={}; timing={}
        for oid in members:
            traces=[];times=[]
            for partner in partners:
                pair=(oid,partner) if index==0 else (partner,oid)
                panel=_panel_record(records.get(pair))
                if panel is None:
                    break
                ordered=[panel[k] for k in sorted(panel)]
                traces.append(json.dumps([[row[k] for k in _TRACE_FIELDS] for row in ordered],separators=(',',':')))
                times.extend(row.get('seconds') for row in ordered)
            else:
                if partners:
                    signatures.setdefault(tuple(traces),[]).append(oid)
                    timing[oid]=times
        for group in signatures.values():
            if len(group)<2:
                continue
            group.sort(key=lambda oid:int(oid[1:]))
            fixed=[oid for oid in group if oid in protected]
            winner=fixed[0] if fixed else group[0]
            if not fixed:
                for oid in group[1:]:
                    old,new=timing[winner],timing[oid]
                    if len(old)==len(new) and old and all(isinstance(t,(int,float)) and t>0 for t in [*old,*new]):
                        if median(b/a for a,b in zip(old,new)) < faster_ratio:
                            winner=oid
            dropped=[oid for oid in group if oid!=winner and oid not in fixed]
            if dropped:
                retained[role]=[oid for oid in retained[role] if oid not in dropped]
                decisions.append(dict(role=role,representative=winner,redundant=dropped,
                                      partners=partners,matched_episodes=len(timing[winner]),
                                      rule='equal saved rollout traces; keep older unless materially faster'))
    return retained,decisions


# Stable RRCE generation protocol. Only action selection and data substitution
# change during an experiment. No case-specific handcrafted search advice.
PROMPT_PROTOCOL = 'rrce_strategy_code_v1'
PROBLEM = '''Design one executable operator for Large Neighborhood Search applied to multi-robot rectangular coverage routing. Robots start and end at the depot and cover assigned rectangular regions. A trusted Route-DP evaluates a route using the rectangle entry/sweep states. Minimize makespan (the maximum robot completion time). The host owns the outer search, exact evaluation, acceptance, and local search. Return the complete operator decision logic, not a score policy.'''
CONTRACTS = {
    'destroy': '''from mrta_rect_coverage.core.models import MultiRobotSolution
from mrta_rect_coverage.llm.operator_evolution.protocols import DestroyResult

def destroy(solution, context, rng):
    # implement the complete removal algorithm
    return DestroyResult(partial_solution=MultiRobotSolution(routes=routes), removed_tasks=removed, note="...")

solution.routes is a list of robot routes (lists of integer task IDs).
context has instance, per_robot_costs, route_costs_makespan, remove_count.
context.instance.tasks contains TaskRegion objects (task_id, x_left, x_right, y_bottom, y_top, width, height).
Task IDs are identifiers, not zero-based list indices. Build tasks_by_id = {task.task_id: task for task in context.instance.tasks}, then use tasks_by_id[tid] to access a task. Do not index context.instance.tasks by a task ID or assume contiguous IDs.
The host controls the requested removal count, which can change from one call to the next. Remove exactly context.remove_count distinct existing tasks. Preserve the original robot and relative order of all retained tasks. No insertion_pricer or solver object is available in DestroyContext.''',
    'repair': '''from mrta_rect_coverage.core.models import MultiRobotSolution
from mrta_rect_coverage.llm.operator_evolution.protocols import RepairResult

def repair(partial_solution, unassigned_tasks, context, rng):
    # implement the complete reconstruction algorithm
    return RepairResult(solution=MultiRobotSolution(routes=routes), note="...")

partial_solution.routes is a list of robot routes (lists of integer task IDs).
context has instance, per_robot_costs (partial route costs), route_costs_makespan, bottleneck_route_id, insertion_pricer.
context.instance.tasks contains TaskRegion objects (task_id, x_left, x_right, y_bottom, y_top, width, height).
Task IDs are identifiers, not zero-based list indices. Build tasks_by_id = {task.task_id: task for task in context.instance.tasks}, then use tasks_by_id[tid] to access a task. Do not index context.instance.tasks by a task ID or assume contiguous IDs.
Exact pricing API: context.insertion_pricer.insertion_costs(route, task_id) returns exact route costs in insertion-slot order; best_insertion(route, task_id) returns (position, exact_cost); route_cost(route) returns exact route cost. These are route costs, not projected global makespan. Account for unchanged routes when computing makespan and update affected route costs after insertion.
Insert every unassigned task exactly once. Preserve the original robot and relative order of all retained tasks. The number of unassigned tasks varies; support empty routes. Do not reimplement DP.'''
}
EXECUTION = '''Use the supplied rng; do not reset it. Do not mutate the input solution. Support different numbers of tasks and robots. Use only standard-library utilities and the public project types listed above. Do not redefine or shadow those types. No file/network access, subprocesses, global mutable state, or hardcoded instance IDs. Same-file helpers are allowed. Native reference code may use host internals; translate its decision principles to this public interface. Do not implement the outer search or local search.'''
ACTIONS = {
    'seeded': 'Refine the measured best native parent. Preserve its useful decision principles and introduce a substantive change in operator behavior.',
    'de_novo': 'Independently invent a search mechanism from the problem, public interface and opposite-role context. No same-role parent, strategy example or performance data is supplied.',
    'single_side_refine': 'Refine this role in a strong measured pair while holding the opposite-role partner fixed. Preserve useful decisions and improve their measured weaknesses.',
    'homogeneous_crossover': 'Analyze the complementary decision mechanisms of the parent operators. Generate a new operator that integrates their useful algorithmic principles while preserving the required interface and feasibility constraints.',
    'reflective_redesign': 'Compare the weak parent with the strong reference and their measured performance. Redesign a core decision mechanism to address the observed weakness.',
    'joint_crossover': 'Integrate useful mechanisms from the parent pairs and coordinate with the opposite-role reference. Produce only the requested role; remain compatible with other partners.',
    'diversity_injection': 'Discover a distinct search mechanism not represented by the active strategy descriptions. Introduce a substantive new decision principle.',
    'efficiency_improvement': 'Reduce the actual computational work of the measured parent while preserving useful search behavior. Explain the repeated computation eliminated and maintain exact evaluation and feasibility.',
}
SELF_DEBUG = 'Correct the reported response or execution error. Preserve the intended algorithmic strategy whenever possible. Return one complete corrected operator using the same public interface and output format.'
OUTPUT = '''Return only the following two sections:
STRATEGY: One concise sentence describing the actual algorithmic mechanism.
CODE:
```python
# One complete executable Python program with the requested entry point.
```
Do not put Python inside JSON. Do not emit other programs, pseudocode, or commentary.'''


def generation_prompt(role, action, generation, *, parents, anchor, sources, graph,
                      descriptions, feedback=None, redundancy=(), intensity_config=None):
    """Stable five-section template with dynamic, measured context only."""
    from ...heuristics.rrce_destroy_intensity import DestroyIntensityPolicy
    policy = DestroyIntensityPolicy.from_config(intensity_config or {'destroy_fraction': .2})
    index = 0 if role == 'destroy' else 1
    directive = SELF_DEBUG if feedback else ACTIONS[action]
    if not feedback and action in ('homogeneous_crossover', 'joint_crossover') and len(parents)<2:
        directive += ' Only one distinct parent is available for this role; perform a substantive refinement instead.'
    if not feedback and action not in ('de_novo', 'efficiency_improvement'):
        directive += ' Change meaningful search decisions, not just names, comments or equivalent code.'
    context = [f'Role={role}; action={action}; generation={generation}; protocol={PROMPT_PROTOCOL}.',
               'Host destroy-intensity schedule (not controlled by the operator): '+json.dumps(dict(base=policy.base,stagnation_moves=policy.thresholds,fractions=policy.levels,pulse_width_moves=policy.pulse_width_moves,repeat_period_moves=policy.repeat_period_moves))+('. Each pulse starts at its threshold and repeats every repeat_period_moves; outside pulse windows the base fraction applies.' if policy.pulse_width_moves is not None else '.')+' Global best improvement resets stagnation. Both upper and lower change between completed moves.']
    if action != 'de_novo':
        nodes = sorted((n for n in graph['nodes'] if n['role']==role and n['partners']),
                       key=lambda n:(-n['best_pair'],-n['observed_mean'],n['operator_id']))
        strong = nodes[0]['operator_id'] if nodes else None
        weak = nodes[-1]['operator_id'] if nodes else None
        same = list(dict.fromkeys([*parents,*([strong,weak] if action!='seeded' else [])]))
        same = [oid for oid in same if oid]
        for oid in same:
            tags = [tag for tag,yes in [('parent',oid in parents),('strong',oid==strong),('weak',oid==weak)] if yes]
            context.append(f'Same-role reference {oid} ({", ".join(tags)}):\n'+sources(oid))
        relevant = []
        for e in _valid(graph):
            if pair_id(e)[index] not in same and pair_id(e)[1-index] != anchor:
                continue
            # Avoid repeating verbose raw trajectories. All feedback comes from
            # the already completed common-panel rollouts, not a new test.
            stages = [dict(steps=x['steps'],gains=x['best_gains'],last_improvement=x['last_improvement_step'])
                      for x in e.get('search_progress',[])]
            relevant.append(dict(d=e['destroy_id'],r=e['repair_id'],fitness=e['fitness'],
                   episode_gains=e.get('episode_gains',[]),mean_seconds=e.get('mean_seconds'),
                   interaction=e.get('interaction'),progress=stages))
        context.append('Measured performance (higher gain, lower cost preferred): fixed continuous single-solution D/R + Priced LS + SA moves, starting from the common Best-of-five + initial LS solution. Fitness is mean relative best-so-far makespan gain. Episode vectors follow the common instance/seed panel order; progress contains quartile best-so-far gains and the last global improvement step. Interaction is an observed residual, not causal evidence.\n'+json.dumps(relevant,ensure_ascii=False,separators=(',',':')))
        context.append('Active strategy descriptions (not evidence of behavior):\n'+json.dumps(descriptions,ensure_ascii=False))
        if redundancy:
            context.append('Recent matching rollout traces (finite-panel observation):\n'+json.dumps(list(redundancy)[-4:],ensure_ascii=False))
    if anchor:
        context.append(f'Opposite-role partner {anchor} (reference only; do not implement or call it):\n'+sources(anchor))
    if feedback:
        context.append('Previous attempt and error:\n'+feedback)
    return '\n\n'.join(('[Problem Description]\n'+PROBLEM,
                      '[Operator Contract]\n'+CONTRACTS[role]+'\n\n'+EXECUTION,
                      '[Evolution Instruction]\n'+directive,
                      '[Evolutionary Context]\n'+'\n\n'.join(context),
                      '[Output Specification]\n'+OUTPUT))+'\n'
