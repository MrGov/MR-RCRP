"""One deterministic Best-of-five + one Priced LS start per instance.

All upper rollouts and lower comparison arms receive independent copies of the
same route list. The cache is run-local and stores actual construction cost.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from time import perf_counter

from ..core.models import MultiRobotSolution
from .alns_solver import _dp_greedy_constructor
from .constructors import round_robin_constructor
from .rrce_destroy_intensity import DestroyIntensityPolicy
from .rrce_single_solver import RRCEPairSolver, make_config, clone

SCHEMA = 'rrce_best_of_five_initial_ls_v1'


def axis_blocks(instance, axis):
    # Same deterministic contiguous-block construction as the historical
    # PopulationPairSolver._axis_block_constructor; no population is created.
    def key(task):
        x = (task.x_left + task.x_right) / 2.0
        y = (task.y_bottom + task.y_top) / 2.0
        return (x,y,task.task_id) if axis=='x' else (y,x,task.task_id)
    tasks = sorted(instance.tasks, key=key)
    routes = [[] for _ in range(instance.robot_count)]
    for i,task in enumerate(tasks):
        robot = min(instance.robot_count-1, i*instance.robot_count//len(tasks))
        routes[robot].append(task.task_id)
    return MultiRobotSolution(routes=routes)


def build_initialization(instance, config):
    start = perf_counter()
    # Separate solver/cache/RNG from every measured search episode.
    solver = RRCEPairSolver(instance, constructor='spatial_sort',
        config=make_config(config, 0, iterations=1),
        intensity_policy=DestroyIntensityPolicy.from_config(config))
    candidates = [
        ('spatial_sort', clone(solver.initial_solution)),
        ('dp_greedy', _dp_greedy_constructor(instance, solver.route_dp, solver.insertion_pricer)),
        ('round_robin', round_robin_constructor(instance)),
        ('x_blocks', axis_blocks(instance,'x')),
        ('y_blocks', axis_blocks(instance,'y')),
    ]
    rows = []
    for name, solution in candidates:
        if not solver._is_valid_full_solution(solution):
            raise RuntimeError(f'Invalid initial constructor: {name}')
        value = solver.solution_evaluator.evaluate(solution).makespan
        if not math.isfinite(value) or value <= 0:
            raise RuntimeError(f'Invalid constructor makespan: {name}')
        rows.append(dict(constructor=name,makespan=value))
    winner = min(range(len(rows)), key=lambda i:rows[i]['makespan'])
    pre = rows[winner]['makespan']
    construct_seconds = perf_counter()-start
    t = perf_counter()
    refined, evaluation = solver._run_local_search(clone(candidates[winner][1]),
        max_iterations=config['lower_ls_max_iterations'])
    ls_seconds = perf_counter()-t
    if (not solver._is_valid_full_solution(refined) or not math.isfinite(evaluation.makespan)
            or evaluation.makespan <= 0 or evaluation.makespan > pre+1e-7):
        raise RuntimeError('Invalid initial Priced LS result')
    return dict(constructor_candidates=rows, selected_constructor=rows[winner]['constructor'],
                pre_initial_ls_makespan=pre, initial_makespan=evaluation.makespan,
                routes=clone(refined).routes, construction_seconds=construct_seconds,
                initial_ls_seconds=ls_seconds, initialization_seconds=perf_counter()-start)


def load_initializations(output, config):
    path = Path(output)/'initial_solutions.json'
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding='utf-8'))
    if (value.get('schema')!=SCHEMA or
            value.get('ls_max_iterations')!=config['lower_ls_max_iterations']):
        raise ValueError('Initial solution cache uses a different protocol')
    return value['entries']


def ensure_initialization(iid, instance, config, output, cache):
    if iid not in cache:
        cache[iid] = build_initialization(instance,config)
        path = Path(output)/'initial_solutions.json'
        tmp = path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(dict(schema=SCHEMA,ls_max_iterations=config['lower_ls_max_iterations'],
                                       entries=cache),ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
        tmp.replace(path)
    return cache[iid]


def install_initialization(solver, entry):
    solver.initial_solution = MultiRobotSolution(routes=[list(r) for r in entry['routes']])
    if not solver._is_valid_full_solution(solver.initial_solution):
        raise ValueError('Stored common initial solution is infeasible')
    actual = solver.solution_evaluator.evaluate(solver.initial_solution).makespan
    if not math.isclose(actual,entry['initial_makespan'],rel_tol=1e-9,abs_tol=1e-8):
        raise ValueError('Stored common initial solution changed under exact evaluation')
