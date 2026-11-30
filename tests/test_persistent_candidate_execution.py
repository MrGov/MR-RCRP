import hashlib
import random
from pathlib import Path

from mrta_rect_coverage.core.instance_loader import load_instance
from mrta_rect_coverage.core.models import MultiRobotSolution
from mrta_rect_coverage.heuristics.alns_solver import ALNSConfig, ALNSSolver
from mrta_rect_coverage.llm.operator_evolution.persistent_candidate_execution import PersistentCandidateProxy

ROOT = Path(__file__).resolve().parents[1]


def write_proxy(tmp_path, body):
    source = (
        "from mrta_rect_coverage.llm.operator_evolution.protocols import RepairResult\n"
        + body
    )
    path = tmp_path / "candidate.py"
    path.write_text(source, encoding="utf-8")
    return PersistentCandidateProxy(path, "repair", hashlib.sha256(source.encode()).hexdigest())


def test_namespace_reset_hash_check_timeout_and_recovery(tmp_path):
    proxy = write_proxy(
        tmp_path,
        'counter = []\ndef repair(partial_solution, unassigned_tasks, context, rng):\n'
        '    counter.append(1)\n'
        '    if len(counter)>1:\n        raise ValueError("leaked namespace")\n'
        '    if unassigned_tasks:\n        while True:\n            pass\n'
        '    return RepairResult(solution=partial_solution)\n',
    )
    args = (MultiRobotSolution([[], []]), [], None, random.Random(0))
    try:
        assert proxy.execute(args, timeout_ms=1000).status == "success"
        assert proxy.execute(args, timeout_ms=1000).status == "success"
        assert proxy.execute((args[0], [1], None, args[3]), timeout_ms=30).status == "timeout"
        assert proxy._process is None
        assert proxy.execute(args, timeout_ms=1000).status == "success"
        assert proxy.process_starts == 2
        proxy.path.write_text(proxy.path.read_text() + "\n# changed", encoding="utf-8")
        assert proxy.execute(args, timeout_ms=1000).status == "source_hash_mismatch"
        assert proxy._process is None
    finally:
        proxy.close()


def test_timeout_retains_alns_feasibility_fallback(tmp_path):
    instance = load_instance(ROOT / "data/R2_T10_0.txt")
    proxy = write_proxy(
        tmp_path,
        "def repair(partial_solution, unassigned_tasks, context, rng):\n"
        "    while True:\n        pass\n",
    )
    proxy.timeout_ms = 20
    solver = ALNSSolver(
        instance,
        constructor="spatial_sort",
        config=ALNSConfig.enhanced(iterations=1, random_seed=0),
    )
    solver.register_development_repair(proxy, name="timeout_repair")
    solver._select_operators = lambda context: ("random_destroy", "timeout_repair", "timeout_test")
    try:
        result = solver.solve()
        assert len(result.fallback_events) == 1
        assert sorted(task for route in result.best_solution.routes for task in route) == list(range(1, 11))
        assert solver.solution_evaluator.evaluate(result.best_solution) == result.best_evaluation
    finally:
        proxy.close()
