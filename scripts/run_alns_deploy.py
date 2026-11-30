"""Independent single-instance runner for manual ALNS and Population-ALNS pairs."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

import yaml

from mrta_rect_coverage.core.instance_loader import load_instance
from mrta_rect_coverage.heuristics.alns_solver import ALNSConfig, ALNSSolver
from mrta_rect_coverage.heuristics.population_alns import PopulationPairSolver
from mrta_rect_coverage.heuristics.structural_search import (
    PairPortfolioSolver,
)
from mrta_rect_coverage.visualization.plot_search import (
    plot_convergence_curve,
    plot_operator_usage_histogram,
)
from mrta_rect_coverage.visualization.plot_solution import plot_solution


ROOT = Path(__file__).resolve().parents[1]
PAIRS = [
    ("random_destroy", "greedy_insertion"),
    ("bottleneck_route_destroy", "regret_k_insertion"),
]
def project_path(value: str | Path) -> Path:
    path = Path(value)
    return path.resolve() if path.is_absolute() else (ROOT / path).resolve()


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_yaml(path: Path) -> dict:
    raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("配置文件必须是 YAML 映射/object")
    return raw


def positive_finite(value: object, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{label} 必须是正的有限数字")
    return float(value)


def requested_budget(config: dict, task_count: int) -> float:
    budget_conf = config["solver"]["time_budget"]
    policy = budget_conf.get("policy", "per_task")
    if policy == "per_task":
        return positive_finite(
            budget_conf.get("seconds_per_task"), "seconds_per_task"
        ) * task_count
    if policy == "frozen_study":
        table = budget_conf.get("frozen_seconds_by_tasks", {})
        value = table.get(task_count, table.get(str(task_count)))
        if value is None:
            raise ValueError(
                f"frozen_study 未定义 T{task_count} 时间预算；原冻结研究只覆盖 T20/T40/T60/T80/T100"
            )
        return positive_finite(value, f"T{task_count} 的冻结预算")
    raise ValueError(f"未知 time_budget.policy: {policy}")


def json_write(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def write_iterations_csv(path: Path, history: list[dict]) -> None:
    columns = [
        "iteration", "destroy", "repair", "phase", "selection_action",
        "accepted", "accept_reason", "current_makespan", "best_makespan",
        "candidate_makespan", "temperature", "elapsed_seconds",
        "score_raw", "score_effective", "fallback_used",
    ]
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(history)


def run(args: argparse.Namespace) -> Path:
    config_path = project_path(args.config)
    cfg = read_yaml(config_path)
    solver_cfg = cfg["solver"]
    mode = args.mode or solver_cfg.get("mode", "manual")
    if mode not in {"manual", "manual_pairs", "population_manual_pairs"}:
        raise ValueError(f"不支持的 mode: {mode}")
    use_population = mode == "population_manual_pairs"

    instance_path = project_path(cfg["instance_path"])
    if not instance_path.is_file():
        raise FileNotFoundError(f"算例文件不存在: {instance_path}")
    output_cfg = cfg.get("output", {})
    seed = int(solver_cfg.get("random_seed", 23))
    run_started = perf_counter()
    instance = load_instance(instance_path)
    budget = requested_budget(cfg, instance.task_count)
    # Optional debugging override: still time-driven and still proportional to task count.
    # Does not mutate the frozen YAML or enable a fixed iteration limit.
    if args.seconds_per_task is not None:
        if solver_cfg["time_budget"].get("policy", "per_task") != "per_task":
            raise ValueError("--seconds-per-task 仅适用于 time_budget.policy=per_task")
        budget = positive_finite(args.seconds_per_task, "--seconds-per-task") * instance.task_count
    include_setup = solver_cfg["time_budget"].get("include_setup", True)
    if type(include_setup) is not bool:
        raise TypeError("time_budget.include_setup 必须是 true 或 false")
    capture_states = output_cfg.get("capture_operator_states", True)
    if type(capture_states) is not bool:
        raise TypeError("output.capture_operator_states 必须是 true 或 false")

    config = ALNSConfig.enhanced(
        iterations=None,                           # 关闭迭代次数停止规则
        max_runtime_seconds=budget,                # 启用按规模时间停止
        random_seed=seed,
        destroy_fraction=float(solver_cfg.get("destroy_fraction", .2)),
        segment_length=int(solver_cfg.get("segment_length", 10)),
        priced_local_search=bool(solver_cfg.get("priced_local_search", True)),
        capture_operator_states=capture_states,
        acceptance=solver_cfg.get("acceptance", "simulated_annealing"),
    )
    constructor = solver_cfg.get("constructor", "spatial_sort")
    if use_population:
        pop_cfg = solver_cfg.get("population", {})
        solver = PopulationPairSolver(
            instance,
            constructor=constructor,
            config=config,
            population_size=(
                args.psize if args.psize is not None else int(pop_cfg.get("size", 10))
            ),
            diversity_weight=float(pop_cfg.get("diversity_weight", 0.15)),
            quality_gap=float(pop_cfg.get("quality_gap", 0.12)),
            acceptance_mode=(
                args.population_acceptance or str(pop_cfg.get("acceptance_mode", "all"))
            ),
        )
    else:
        cls = ALNSSolver if mode == "manual" else PairPortfolioSolver
        solver = cls(instance, constructor=constructor, config=config)

    pairs = PAIRS
    if mode != "manual":
        solver.set_pairs(pairs)

    setup_seconds = perf_counter() - run_started
    if include_setup:
        remaining = budget - setup_seconds
        if remaining <= 0:
            raise RuntimeError(
                f"初始化耗时 {setup_seconds:.3f}s 已用尽 T{instance.task_count} "
                f"总预算 {budget:.3f}s，请增大 seconds_per_task 或选择更大算例"
            )
        solver.config.max_runtime_seconds = remaining

    result = solver.solve()

    # Measure end-to-end time separately from solve() for the total budget.
    runtime_before_verification = perf_counter() - run_started

    # Final feasibility and exact-cost verification are performed outside the
    # search allowance, as a separate diagnostic (not a search improvement).
    verification_started = perf_counter()
    verified = solver.solution_evaluator.evaluate(result.best_solution)
    if not math.isclose(verified.makespan, result.best_evaluation.makespan, rel_tol=1e-9, abs_tol=1e-7):
        raise AssertionError("独立 Route-DP 验证与求解器最优值不一致")
    verification_seconds = perf_counter() - verification_started

    root_out = project_path(output_cfg.get("root_dir", "outputs/population_alns_v1"))
    run_name = (
        f"{instance_path.stem}_{mode}_seed{seed}_"
        f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')}"
    )
    out = project_path(args.output_dir) if args.output_dir else root_out / run_name
    out.mkdir(parents=True, exist_ok=False)  # never overwrite an earlier run

    operator_stats = {
        group: {name: asdict(rec) for name, rec in records.items()}
        for group, records in result.operator_usage_stats.items()
    }
    report = {
        "instance_path": str(instance_path),
        "instance_sha256": file_sha256(instance_path),
        "mode": mode,
        "pairs": [list(p) for p in pairs] if mode != "manual" else None,
        "config_path": str(config_path),
        "config_sha256": file_sha256(config_path),
        "robots": instance.robot_count,
        "tasks": instance.task_count,
        "budget_policy": solver_cfg["time_budget"]["policy"],
        "budget_seconds": budget,
        "debug_seconds_per_task_override": args.seconds_per_task,
        "include_setup_in_budget": include_setup,
        "setup_seconds": setup_seconds,
        "solver_budget_seconds": solver.config.max_runtime_seconds,
        "solver_runtime_seconds": result.runtime_seconds,
        "end_to_end_before_verification_seconds": runtime_before_verification,
        # Under search-only budgets, setup/population initialization is not an overrun.
        "budget_overshoot_seconds": (
            max(0.0, runtime_before_verification - budget)
            if include_setup else max(0.0, result.runtime_seconds - budget)
        ),
        "end_to_end_minus_search_budget_seconds": (
            runtime_before_verification - budget
        ),
        "verification_seconds_excluded_from_budget": verification_seconds,
        "iterations_limit": None,
        "iterations_completed": result.iterations_completed,
        "incomplete_iterations": result.incomplete_iterations,
        "termination_reason": result.termination_reason,
        "initial_makespan": result.initial_makespan,
        "population_size_requested": getattr(result, "requested_population_size", None),
        "population_acceptance_mode": getattr(solver, "acceptance_mode", None),
        "population_size_effective": getattr(result, "effective_population_size", None),
        "generations_completed": getattr(result, "generations_completed", None),
        "generations_attempted": getattr(result, "generations_attempted", None),
        "population_initialization_seconds": getattr(result, "population_initialization_seconds", None),
        "base_initial_makespan": getattr(result, "base_initial_makespan", None),
        "best_makespan": result.best_evaluation.makespan,
        "final_route_dp_verified_makespan": verified.makespan,
        "best_routes": result.best_solution.routes,
        "per_robot_costs": result.best_evaluation.per_robot_costs,
        "state_chains": [ev.chosen_state_ids for ev in result.best_evaluation.route_evaluations],
        "route_dp_calls": result.route_dp_calls,
        "route_dp_cache_misses": result.route_dp_cache_misses,
        "route_dp_statistics": solver.route_dp.statistics(),
        "incremental_pricer_statistics": solver.insertion_pricer.statistics(),
        "operator_stats": operator_stats,
        "pair_stats": getattr(solver, "deployment_stats", None),
        "operator_time_stats": result.operator_time_stats,
        "timing_breakdown_seconds": result.timing_breakdown_seconds,
        "fallback_events": result.fallback_events,
        "incomplete_iteration_records": result.incomplete_iteration_records,
        "executors_summary": {},
    }
    json_write(out / "summary.json", report)
    json_write(out / "iterations.json", result.iteration_history)
    if use_population:
        json_write(out / "population_history.json", result.population_history)
        json_write(out / "final_population_routes.json", result.final_population_routes)
    write_iterations_csv(out / "iterations.csv", result.iteration_history)
    if output_cfg.get("save_kernel_events", True) and kernels:
        json_write(out / "kernel_events.json", {k: v.events for k, v in kernels.items()})
        json_write(out / "kernel_records.json", {k: v.records for k, v in kernels.items()})
    if output_cfg.get("save_executor_samples", False) and executors:
        json_write(out / "executor_samples.json", {k: v.samples for k, v in executors.items()})

    if output_cfg.get("plots", True):
        try:
            dpi = int(output_cfg.get("dpi", 120))
            plot_convergence_curve(result.iteration_history, out, dpi=dpi)
            plot_operator_usage_histogram(result.operator_usage_stats, out, dpi=dpi)
            plot_solution(instance, result.best_evaluation, solver.states_by_task, out, dpi=dpi)
        except Exception as exc:
            (out / "plot_error.txt").write_text(f"{type(exc).__name__}: {exc}", encoding="utf-8")

    if use_population:
        json_write(
        out / "initialization_diagnostics.json",
        solver.initialization_diagnostics)

    print(f"模式: {mode}; 实例: {instance.name} ({instance.robot_count} robots, {instance.task_count} tasks)")
    print(f"时间预算: {budget:.3f}s, setup: {setup_seconds:.3f}s, solver: {result.runtime_seconds:.3f}s")
    print(f"迭代上限: None; 完成迭代: {result.iterations_completed}; 停止原因: {result.termination_reason}")
    print(f"初始 Makespan: {result.initial_makespan:.6f}; 最佳 Makespan: {result.best_evaluation.makespan:.6f}")
    if use_population:
        print(f"种群规模 P: {result.effective_population_size}/{result.requested_population_size}; "
              f"完整代数: {result.generations_completed}; "
              f"种群初始化: {result.population_initialization_seconds:.3f}s")
    if mode != "manual":
        print("算子配对统计:", getattr(solver, "deployment_stats", {}))
    print(f"结果保存: {out}")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="configs/population_alns.yaml")
    parser.add_argument(
        "--mode",
        choices=("manual", "manual_pairs", "population_manual_pairs"),
        default=None,
    )
    parser.add_argument("--seconds-per-task", type=float, default=None,
                        help="调试时临时覆盖每任务秒数，仍保持 iterations=None 和规模相关时间停止")
    parser.add_argument("--psize", type=int, default=None,
                        help="覆盖 population.size，例如 --psize 10")
    parser.add_argument("--population-acceptance", choices=("all", "sa"), default=None,
                        help="all=整代父子选优，sa=先SA接纳再管理种群")
    parser.add_argument("--output-dir", default=None,
                        help="自定义新的结果文件夹；已存在时拒绝覆盖")
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()
