"""Generational population ALNS/LNS, compatible with PairPortfolioSolver kernels.

One generation evaluates up to P children from a frozen snapshot of P parents.
A child enters survivor selection if it passes the configurable SA gate (or if
acceptance_mode='all'); a global elite is retained regardless of the gate.
Population initialization is recorded separately from the N*seconds_per_task
search budget. This is an experimental alternative, not a replacement for B1.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from time import perf_counter

from ..core.models import MultiRobotSolution, SolutionEvaluation
from .alns_solver import (
    ALNSResult,
    _dp_greedy_constructor,
)
from .local_search import run_stronger_local_search
from .priced_local_search import run_priced_local_search
from .search_budget import SearchBudgetExhausted
from .structural_search import PairPortfolioSolver
from .constructors import (
    round_robin_constructor,
    spatial_sort_constructor,
)

@dataclass
class PopulationALNSResult(ALNSResult):
    generations_completed: int = 0
    generations_attempted: int = 0
    population_initialization_seconds: float = 0.0
    requested_population_size: int = 10
    effective_population_size: int = 0
    population_history: list[dict] = field(default_factory=list)
    final_population_routes: list[list[list[int]]] = field(default_factory=list)
    base_initial_makespan: float = 0.0


@dataclass
class _Individual:
    solution: MultiRobotSolution
    evaluation: SolutionEvaluation


def _clone(solution: MultiRobotSolution) -> MultiRobotSolution:
    return MultiRobotSolution(routes=[list(route) for route in solution.routes])


def _identity(solution: MultiRobotSolution) -> tuple:
    # Robot labels are exchangeable in the homogeneous MR-RCRP model.
    return tuple(sorted(tuple(route) for route in solution.routes))


def _features(solution: MultiRobotSolution) -> tuple[frozenset, frozenset]:
    assigned_together = set()
    directed_edges = set()
    for route in solution.routes:
        for i, task in enumerate(route):
            for other in route[i + 1:]:
                assigned_together.add((min(task, other), max(task, other)))
        directed_edges.update(zip(route, route[1:]))
    return frozenset(assigned_together), frozenset(directed_edges)


def _jaccard_distance(a: frozenset, b: frozenset) -> float:
    union = a | b
    return 0.0 if not union else 1.0 - len(a & b) / len(union)


def _distance(a: tuple, b: tuple) -> float:
    return 0.5 * _jaccard_distance(a[0], b[0]) + 0.5 * _jaccard_distance(a[1], b[1])


class PopulationPairSolver(PairPortfolioSolver):
    """P parents -> P destroy/repair/LS trials -> one joint survivor selection."""

    def __init__(self, *args, population_size=10, diversity_weight=0.15,
                 quality_gap=0.12, acceptance_mode="all", **kwargs):
        super().__init__(*args, **kwargs)
        if not isinstance(population_size, int) or population_size < 1:
            raise ValueError("population_size must be a positive integer")
        if not 0.0 <= diversity_weight <= 1.0 or not 0.0 <= quality_gap < 1.0:
            raise ValueError("invalid population diversity/quality parameters")
        if acceptance_mode not in {"sa", "all"}:
            raise ValueError("acceptance_mode must be 'sa' or 'all'")
        self.population_size = population_size
        self.diversity_weight = diversity_weight
        self.quality_gap = quality_gap
        self.acceptance_mode = acceptance_mode


    def _axis_block_constructor(
        self,
        axis: str,
    ) -> MultiRobotSolution:
        """
        按矩形中心的 x 或 y 坐标排序，
        再将连续任务块分配给不同机器人。
        """

        if axis not in {"x", "y"}:
            raise ValueError("axis must be x or y")

        def sort_key(task):
            cx = (task.x_left + task.x_right) / 2.0
            cy = (task.y_bottom + task.y_top) / 2.0

            if axis == "x":
                return (cx, cy, task.task_id)

            return (cy, cx, task.task_id)

        tasks = sorted(
            self.instance.tasks,
            key=sort_key,
        )

        robot_count = self.instance.robot_count
        task_count = len(tasks)

        routes = [[] for _ in range(robot_count)]

        for i, task in enumerate(tasks):

            robot = min(
                robot_count - 1,
                i * robot_count // task_count,
            )

            routes[robot].append(task.task_id)

        return MultiRobotSolution(routes=routes)

    
    def _perturb(self, seed: MultiRobotSolution, moves: int) -> MultiRobotSolution:
        routes = [list(route) for route in seed.routes]
        for _ in range(moves):
            nonempty = [i for i, route in enumerate(routes) if route]
            if not nonempty:
                break
            source = self.rng.choice(nonempty)
            pos = self.rng.randrange(len(routes[source]))
            task = routes[source].pop(pos)
            target = self.rng.randrange(len(routes))
            insert_at = self.rng.randrange(len(routes[target]) + 1)
            routes[target].insert(insert_at, task)
            # Occasional reversal creates a different order without changing tasks.
            if self.rng.random() < 0.25 and len(routes[target]) > 2:
                left, right = sorted(self.rng.sample(range(len(routes[target])), 2))
                routes[target][left:right + 1] = reversed(routes[target][left:right + 1])
        return MultiRobotSolution(routes=routes)

    
    def _initialize_population(
        self,
    ) -> tuple[list[_Individual], float]:
        """
        多启发式初始化：
        1. 使用不同构造器生成候选；
        2. 检查完整性并去重；
        3. 对重复解、已有候选进行扰动；
        4. 从候选池中按质量和多样性选择 P 个个体。
        """
        # ==================================================
        # A. 保存原始配置构造器得到的基础解
        # ==================================================
        base = _clone(self.initial_solution)
        base_eval = self.solution_evaluator.evaluate(base)
        pool = [_Individual(base, base_eval)]
        seen = {_identity(base)}
        sources = {
            _identity(base): "configured_constructor"
        }
        duplicate_count = 0
        # P=1 时保留原有基础解，有助于单解回归测试
        if self.population_size == 1:
            self.initialization_diagnostics = {
                "candidate_count": 1,
                "selected_count": 1,
                "duplicates": 0,
                "perturbation_attempts": 0,
                "selected_origins": [
                    "configured_constructor"
                ],
            }
            return pool, base_eval.makespan
        # ==================================================
        # B. 定义统一的候选解登记函数
        # ==================================================
        def add_candidate(
            solution: MultiRobotSolution,
            origin: str,
        ) -> bool:
            nonlocal duplicate_count
            # 首先检查是否是完整可行解
            if not self._is_valid_full_solution(solution):
                raise RuntimeError(
                    f"Invalid initialization solution: {origin}"
                )
            key = _identity(solution)
            # 已存在等价解则不再加入
            if key in seen:
                duplicate_count += 1
                return False
            evaluation = (
                self.solution_evaluator.evaluate(solution)
            )
            seen.add(key)
            pool.append(
                _Individual(
                    _clone(solution),
                    evaluation,
                )
            )
            sources[key] = origin
            return True
        # ==================================================
        # C. 定义不同初始化启发式
        # ==================================================
        constructors = [
            (
                "round_robin",
                lambda: round_robin_constructor(self.instance),
            ),
            (
                "spatial_sort",
                lambda: spatial_sort_constructor(self.instance),
            ),
            (
                "dp_greedy",
                lambda: _dp_greedy_constructor(
                    self.instance,
                    self.route_dp,
                    self.insertion_pricer,
                ),
            ),
            (
                "x_blocks",
                lambda: self._axis_block_constructor("x"),
            ),
            (
                "y_blocks",
                lambda: self._axis_block_constructor("y"),
            ),
        ]
        # ==================================================
        # D. 首先执行多种构造方法
        # =================================================
        for name, make_solution in constructors:
            trial = make_solution()
            added = add_candidate(trial, name)
            # 若构造器给出重复解，则扰动一次
            if not added:
                perturbed = self._perturb(
                    trial,
                    moves=1 + self.rng.randrange(
                        max(1, min(6, self.instance.task_count))
                    ),
                )
                add_candidate(
                    perturbed,
                    f"{name}+perturb",
                )
        # ==================================================
        # E. 通过进一步扰动构造候选池
        # ==================================================
        # 候选池目标为 2P，最终只筛选 P 个
        candidate_target = 2 * self.population_size
        attempts = 0
        limit = max(50, 30 * self.population_size)
        while (
            len(pool) < candidate_target
            and attempts < limit
        ):
            attempts += 1
            # 从已经得到的不同候选中选择扰动起点
            donor = self.rng.choice(pool)
            intensity = (
                1
                + (attempts - 1)
                % max(1, min(6, self.instance.task_count))
            )
            trial = self._perturb(
                donor.solution,
                intensity,
            )
            add_candidate(
                trial,
                "population_perturbation",
            )
        # ==================================================
        # F. 根据质量与多样性筛选 P 个初始成员
        # ==================================================
        members = self._select_survivors(
            parents=[],
            offspring=pool,
        )
        # ==================================================
        # G. 保存初始化诊断信息
        # ==================================================
        self.initialization_diagnostics = {
            "candidate_count": len(pool),
            "selected_count": len(members),
            "duplicates": duplicate_count,
            "perturbation_attempts": attempts,
            "base_makespan": base_eval.makespan,
            "selected_makespans": [
                x.evaluation.makespan
                for x in members
            ],
            "selected_origins": [
                sources[_identity(x.solution)]
                for x in members
            ],
        }

        return members, base_eval.makespan


    def _select_survivors(self, parents: list[_Individual],
                          offspring: list[_Individual]) -> list[_Individual]:
        unique = {}
        for ind in [*parents, *offspring]:
            key = _identity(ind.solution)
            if key not in unique or ind.evaluation.makespan < unique[key].evaluation.makespan:
                unique[key] = ind
        candidates = sorted(unique.values(), key=lambda x: x.evaluation.makespan)
        best = candidates[0].evaluation.makespan
        retained = [candidates.pop(0)]  # strict elite preservation
        signatures = [_features(retained[0].solution)]
        while candidates and len(retained) < self.population_size:
            qualified = [c for c in candidates
                         if c.evaluation.makespan <= best * (1.0 + self.quality_gap)]
            choices = qualified or candidates
            def score(ind):
                quality = (ind.evaluation.makespan - best) / max(1.0, abs(best))
                signature = _features(ind.solution)
                novelty = min(_distance(signature, old) for old in signatures)
                return (quality - self.diversity_weight * novelty,
                        ind.evaluation.makespan, _identity(ind.solution))
            winner = min(choices, key=score)
            retained.append(winner)
            signatures.append(_features(winner.solution))
            candidates.remove(winner)
        return retained

    def solve(self) -> PopulationALNSResult:
        if not self.pairs:
            raise ValueError("call set_pairs() before population solve")
        if self.config.iterations is not None or self.config.max_runtime_seconds is None:
            raise ValueError("population search requires iterations=None and a time budget")
        if self.config.decision_driven_selection or self.config.decision_audit:
            raise ValueError("decision audit modes are not implemented in this population solver")
        if self.config.iteration_cost_penalty:
            raise ValueError("iteration_cost_penalty is not implemented in this population solver")

        init_started = perf_counter()
        self.insertion_pricer.clear_cache()
        population, base_makespan = self._initialize_population()
        population_init_seconds = perf_counter() - init_started
        elite = min(population, key=lambda x: x.evaluation.makespan)
        best_solution = _clone(elite.solution)
        best_eval = elite.evaluation
        initial_makespan = best_eval.makespan
        initial_temperature = self._initial_temperature(initial_makespan)

        # Initialization above is not deducted from N*seconds_per_task.
        started_at = perf_counter()
        deadline = started_at + self.config.max_runtime_seconds
        self._structural_deadline = deadline  # shared with StructuralKernel
        calls_start = self.route_dp.statistics()["calls"] + self.generated_route_dp_calls
        misses_start = self.route_dp.statistics()["cache_misses"] + self.generated_route_dp_cache_misses
        history = []
        population_history = []
        incomplete = []
        recent_best = [best_eval.makespan]
        phase_times = {"destroy_execution_seconds": 0.0,
                       "partial_evaluation_seconds": 0.0,
                       "repair_execution_seconds": 0.0,
                       "local_search_seconds": 0.0}
        iteration = 0
        generation = 0
        termination = "time"

        while perf_counter() < deadline:
            generation += 1
            # Frozen parent snapshot: children never become parents in this generation.
            parents = list(population)
            order = list(range(len(parents)))
            self.rng.shuffle(order)
            all_offspring = []
            next_trajectories = list(parents)
            accepted_count = 0
            generation_children = 0
            for parent_index in order:
                #if perf_counter() >= deadline:
                    #break
                parent = parents[parent_index]
                iteration += 1
                iter_started = perf_counter()
                elapsed = iter_started - started_at
                temperature = self._progress_temperature(initial_temperature, elapsed, iteration - 1)
                context = self._build_context(best_eval, parent.evaluation, recent_best)
                destroy_name, repair_name, phase = self._select_operators(context)
                remove_count = max(1, int(self.config.destroy_fraction * self.instance.task_count))
                fallback_start = len(self.fallback_events)
                try:
                    t = perf_counter()
                    partial, removed = self.destroy_ops[destroy_name](
                        parent.solution, parent.evaluation, remove_count)
                    destroy_s = perf_counter() - t
                    #self._check_iteration_budget()
                    # if not self._is_valid_destroy_partition(parent.solution, partial, removed):
                    #     raise ValueError("destroy operator returned an invalid partition")
                    t = perf_counter()
                    partial_eval = self.solution_evaluator.evaluate_partial(partial)
                    partial_s = perf_counter() - t
                    #self._check_iteration_budget()
                    t = perf_counter()
                    repaired = self.repair_ops[repair_name](partial, removed, partial_eval)
                    repair_s = perf_counter() - t
                    #self._check_iteration_budget()
                    if not self._is_valid_full_solution(repaired):
                        raise ValueError("repair operator returned an invalid solution")
                    t = perf_counter()

                    max_ls_iterations = self.instance.task_count
                    if self.config.priced_local_search:
                        child, child_eval = run_priced_local_search( repaired,self.solution_evaluator, self.insertion_pricer,max_iterations=max_ls_iterations)
                    else:
                        child, child_eval = run_stronger_local_search(repaired, self.solution_evaluator, max_iterations=max_ls_iterations)
                    local_s = perf_counter() - t
                    #self._check_iteration_budget()
                    if not self._is_valid_full_solution(child):
                        raise ValueError("local search returned an invalid solution")
                except SearchBudgetExhausted as exc:
                    termination = "structural_budget"
                    incomplete.append({"iteration": iteration, "generation": generation,
                                       "parent_index": parent_index, "phase": exc.phase,
                                       "detail": exc.detail, "solution_retained": True})
                    break

                generation_children += 1
                for key, seconds in (("destroy_execution_seconds", destroy_s),
                                     ("partial_evaluation_seconds", partial_s),
                                     ("repair_execution_seconds", repair_s),
                                     ("local_search_seconds", local_s)):
                    phase_times[key] += seconds
                self._record_operator_time("destroy", destroy_name, destroy_s)
                self._record_operator_time("repair", repair_name, repair_s)

                if self.acceptance_mode == "sa":
                    accepted, reason = self._accept(parent.evaluation, child_eval, temperature)
                else:
                    accepted, reason = True, "population_all_offspring"
                child_individual = _Individual(_clone(child), child_eval)
                all_offspring.append(child_individual)
                if accepted:
                    next_trajectories[parent_index] = child_individual
                    accepted_count += 1
                previous_cost = parent.evaluation.makespan
                score_raw = 0.0
                if child_eval.makespan + 1e-9 < best_eval.makespan:
                    best_solution = _clone(child)
                    best_eval = child_eval
                    score_raw = 8.0
                elif accepted and child_eval.makespan + 1e-9 < previous_cost:
                    score_raw = 3.0
                elif accepted and (self.acceptance_mode == "sa"
                                   or child_eval.makespan <= previous_cost + 1e-9):
                    score_raw = 1.0

                fallback_used = len(self.fallback_events) > fallback_start
                # Credit the complete deployed pair once (not Destroy and Repair separately).
                pair_reward = 0.0 if fallback_used else score_raw
                self._update_operator_stats("destroy", destroy_name, pair_reward)
                self._update_operator_stats("repair", repair_name, pair_reward)
                completed = iteration - len(incomplete)
                if completed % self.config.segment_length == 0:
                    self._update_weights()
                history.append({
                    "iteration": completed, "generation": generation,
                    "parent_index": parent_index, "phase": phase,
                    "destroy": destroy_name, "repair": repair_name,
                    "selection_action": self._selected_pair,
                    "accepted": accepted, "accept_reason": reason,
                    "current_makespan": child_eval.makespan if accepted else previous_cost,
                    "parent_makespan": previous_cost,
                    "candidate_makespan": child_eval.makespan,
                    "candidate_delta": child_eval.makespan - previous_cost,
                    "best_makespan": best_eval.makespan,
                    "temperature": temperature,
                    "score_raw": score_raw, "score_effective": pair_reward,
                    "pair_reward": pair_reward,
                    "fallback_used": fallback_used,
                    "reward_attribution": {"pair": self._selected_pair,
                                           "members": "not_attributed"},
                    "elapsed_seconds": perf_counter() - started_at,
                })
                recent_best.append(best_eval.makespan)
                recent_best = recent_best[-20:]

            # Joint generation update, even if time expired partway through a generation.
            if self.acceptance_mode == "all":
                # True (mu+lambda) elitist selection from P parents and P children.
                population = self._select_survivors(parents, all_offspring)
            elif len(parents) == 1:
                # P=1 retains the original single-trajectory SA transition.
                # Global best is tracked separately, so an accepted worsening
                # can actually become the next current state.
                population = next_trajectories
            else:
                # In SA mode, rejected children cannot enter the next generation;
                # an accepted worsening can survive via quality/diversity selection.
                population = self._select_survivors(
                    next_trajectories,
                    [_Individual(_clone(best_solution), best_eval)])
            population_history.append({
                "generation": generation, "attempted_children": generation_children,
                "target_children": len(parents), "accepted_children": accepted_count,
                "population_size": len(population),
                "population_best": min(x.evaluation.makespan for x in population),
                "population_mean": sum(x.evaluation.makespan for x in population) / len(population),
                "global_best": best_eval.makespan,
                "elapsed_seconds": perf_counter() - started_at,
            })
            if incomplete:
                break

        search_seconds = perf_counter() - started_at
        return PopulationALNSResult(
            best_solution=best_solution,
            best_evaluation=best_eval,
            iteration_history=history,
            operator_usage_stats=self.operator_stats,
            fallback_events=list(self.fallback_events),
            runtime_seconds=search_seconds,
            iterations_completed=len(history),
            route_dp_calls=(self.route_dp.statistics()["calls"] + self.generated_route_dp_calls - calls_start),
            route_dp_cache_misses=(self.route_dp.statistics()["cache_misses"] + self.generated_route_dp_cache_misses - misses_start),
            termination_reason=termination,
            initial_temperature=initial_temperature,
            initial_makespan=initial_makespan,
            timing_breakdown_seconds={**phase_times, "population_initialization_seconds": population_init_seconds,
                                      "search_wall_seconds": search_seconds},
            operator_time_stats={k: {name: list(v) for name, v in grp.items()}
                                 for k, grp in self.operator_time_stats.items()},
            incomplete_iterations=len(incomplete),
            incomplete_iteration_records=incomplete,
            generations_completed=sum(
                row["attempted_children"] == row["target_children"]
                for row in population_history
            ),
            generations_attempted=generation,
            population_initialization_seconds=population_init_seconds,
            requested_population_size=self.population_size,
            effective_population_size=len(population),
            population_history=population_history,
            final_population_routes=[_clone(x.solution).routes for x in population],
            base_initial_makespan=base_makespan,
        )
