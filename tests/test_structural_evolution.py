from pathlib import Path
import random
import pytest

from mrta_rect_coverage.core.instance_loader import load_instance
from mrta_rect_coverage.heuristics.alns_solver import ALNSConfig
from mrta_rect_coverage.heuristics.structural_search import (
    PairPortfolioSolver, StructuralKernel, StructuralExecutor, reference_step,
    validate_actions, MANUAL_PAIRS,
)
from mrta_rect_coverage.llm.operator_evolution.candidate_security import validate_candidate_source

ROOT = Path(__file__).resolve().parents[1]

def test_v3_controller_has_no_legacy_controller_imports_or_bases():
    import ast
    import inspect
    from mrta_rect_coverage.experiments.structural_evolution_v3 import EvolutionV3

    source = Path(inspect.getfile(EvolutionV3)).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imported_modules.update(
        node.module or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    )

    assert EvolutionV3.__bases__ == (object,)
    assert not any(name.endswith("structural_evolution_v2") for name in imported_modules)
    assert not any(name.endswith("structural_population") for name in imported_modules)


def test_resume_rejects_source_set_and_hash_changes(tmp_path, monkeypatch):
    from mrta_rect_coverage.experiments import structural_evolution_v3 as v3

    monkeypatch.setattr(v3, "ROOT", tmp_path)
    source = tmp_path / "solver.py"
    source.write_text("VERSION = 1\n", encoding="utf-8")
    expected = ("solver.py",)
    recorded = {"solver.py": v3.sha(source)}

    v3.verify_source_hashes(expected, recorded)
    with pytest.raises(RuntimeError, match="Source file set changed"):
        v3.verify_source_hashes(expected, {})
    with pytest.raises(RuntimeError, match="Source file set changed"):
        v3.verify_source_hashes(expected, {**recorded, "new.py": "unused"})

    source.write_text("VERSION = 2\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Source drift"):
        v3.verify_source_hashes(expected, recorded)

    source.write_text("VERSION = 1\n", encoding="utf-8")
    source.unlink()
    with pytest.raises(RuntimeError, match="Source drift"):
        v3.verify_source_hashes(expected, recorded)


def test_v3_source_manifest_is_sorted_complete_and_local():
    from mrta_rect_coverage.experiments.structural_evolution_v3 import SOURCE_FILES, ROOT

    assert SOURCE_FILES == tuple(sorted(set(SOURCE_FILES)))
    assert all((ROOT / path).is_file() for path in SOURCE_FILES)
    assert all(not path.startswith(("archive/", "tests/")) for path in SOURCE_FILES)


def test_v3_de_novo_prompt_matches_the_frozen_v2_prompt():
    import hashlib
    from mrta_rect_coverage.experiments.structural_evolution_v3 import EvolutionV3

    controller = object.__new__(EvolutionV3)
    controller.cfg = {"population_size": 10, "population_acceptance": "all"}
    controller.archive = {}
    controller.groups = {}
    prompt = controller.build_prompt("preview_r1_c1", 1, "de_novo", [])

    assert hashlib.sha256(prompt.encode()).hexdigest() == (
        "bc3cc960d69d63b9c01f5717ee21819955943d39169247c86da6db86dca03f4f"
    )

def solver(iterations=5):
    return PairPortfolioSolver(load_instance(ROOT/'data/R2_T10_0.txt'),
        config=ALNSConfig.enhanced(iterations=iterations, random_seed=23))

def test_contract_rejects_illegal_and_overwide_actions():
    f = {'phase':'destroy', 'routes':[[1,2],[3]], 'remove_limit':2}
    for bad in ([1,1], [8], [], [1,2,3], [True]):
        with pytest.raises(ValueError):
            validate_actions(bad,f)
    assert validate_actions([1,3],f)==[1,3]
    f = {'phase':'repair','width':1,'branches':[{'options':[{'task':1,'robot':0,'position':0}]}]}
    with pytest.raises(ValueError):
        validate_actions([{'branch':0,'task':1,'robot':1,'position':0}],f)
    f['branches'][0]['options'].append({'task':2,'robot':0,'position':1})
    with pytest.raises(ValueError):
        validate_actions([{'branch':0,'task':1,'robot':0,'position':0},
                          {'branch':0,'task':1,'robot':0,'position':0}],f)

def test_structural_source_retains_security_checks():
    validate_candidate_source('def search_step(features, rng):\n    return []\n','structural')
    with pytest.raises(ValueError):
        validate_candidate_source('import os\ndef search_step(features, rng):\n    return []\n','structural')

def test_joint_kernel_exact_and_feasible():
    s=solver()
    k=StructuralKernel(s,reference_step)
    e=s.solution_evaluator.evaluate(s.initial_solution)
    p,removed=k.destroy(s.initial_solution,e,4)
    result=k.repair(p,removed,s.solution_evaluator.evaluate_partial(p))
    assert s._is_valid_full_solution(result)
    assert k.records[-1]['price_requests']<=k.price_cap
    assert k.records[-1]['max_live_branches']<=k.width
    assert all(abs(s.route_dp.evaluate_route(r).total_cost-c)<1e-8
               for r,c in zip(result.routes,k.records[-1]['costs']))

def test_only_allowed_pairs_selected_and_credited():
    s=solver(12)
    s.set_pairs(MANUAL_PAIRS[:2])
    r=s.solve()
    assert {(h['destroy'],h['repair']) for h in r.iteration_history}==set(MANUAL_PAIRS[:2])
    assert sum(v['calls'] for v in s.deployment_stats.values())==12
    assert sum(v['reward'] for v in s.deployment_stats.values())==sum(h['score_raw'] for h in r.iteration_history)
    assert all(v.score==0 for records in s.operator_stats.values() for v in records.values())

def test_executor_isolated_timeout_and_cleanup(tmp_path):
    p=tmp_path/'policy.py'
    p.write_text('def search_step(features, rng):\n    return features["routes"][0][:1]\n')
    with StructuralExecutor(p) as ex:
        f={'phase':'destroy','routes':[[1,2]],'remove_limit':1}
        assert ex(f,random.Random(1))==[1]
    assert ex.backend._process is None
    p.write_text('def search_step(features, rng):\n    while True:\n        pass\n')
    with StructuralExecutor(p,timeout_ms=30) as ex:
        with pytest.raises(RuntimeError):
            ex(f,random.Random(1))
    assert ex.backend._process is None

def test_survival_retains_instance_specialist_and_discards_weak(tmp_path):
    from mrta_rect_coverage.experiments.structural_evolution_v3 import EvolutionV3
    study=object.__new__(EvolutionV3)
    study.cfg={'population_quality_floor':.05,'population_capacity':10}
    study.entries={'development':[{},{}]}
    study.archive={n:{'id':n,'origin':'llm','valid':True,
                      'evaluation_status':'fully_evaluated','group':n}
                   for n in ['elite','specialist','weak']}
    study.groups={'elite':{'valid':True,'score':-.03,'mean_relative':-.03,'relative_by_instance':[-.05,-.01]},
                  'specialist':{'valid':True,'score':0.,'mean_relative':0.,'relative_by_instance':[.04,-.04]},
                  'weak':{'valid':True,'score':.1,'mean_relative':.1,'relative_by_instance':[-.01,.21]}}
    members=study.survivors()
    assert 'elite' in members and 'specialist' in members and 'weak' not in members

def test_crlf_artifact_hash_and_normalized_worker_hash(tmp_path):
    import hashlib
    p=tmp_path/'crlf.py'
    p.write_bytes(b'def search_step(features, rng):\r\n    return [1]\r\n')
    digest=hashlib.sha256(p.read_bytes()).hexdigest()
    with StructuralExecutor(p,expected_hash=digest) as ex:
        assert ex({'phase':'destroy','routes':[[1]],'remove_limit':1},random.Random(2))==[1]
    p.write_bytes(b'def search_step(features, rng):\r\n    return [2]\r\n')
    with pytest.raises(ValueError): StructuralExecutor(p,expected_hash=digest)

def test_budget_exhaustion_keeps_last_complete_solution_without_reward():
    import time
    from mrta_rect_coverage.heuristics.structural_search import StructuralKernel, PairPortfolioSolver
    s=solver(iterations=8)
    def slow(features,rng):
        time.sleep(.03)
        return [features['routes'][0][0]]
    k=StructuralKernel(s,slow)
    s=PairPortfolioSolver(s.instance,config=s.config)
    k.solver=s
    s.add_kernel('slow',k)
    s.set_pairs([('slow:destroy','slow:repair')])
    initial=s.solution_evaluator.evaluate(s.initial_solution).makespan
    s.config.max_runtime_seconds=.02
    result=s.solve()
    assert result.termination_reason=='structural_budget'
    assert result.iterations_completed==0
    assert result.incomplete_iterations==1
    assert result.best_evaluation.makespan==initial
    assert s._is_valid_full_solution(result.best_solution)
    assert s.deployment_stats['slow:destroy|slow:repair']['calls']==0
    assert s.deployment_stats['slow:destroy|slow:repair']['attempts']==1
    assert all(h['score_raw']==0 for h in result.iteration_history)
    assert k.records[-1]['status']=='budget_exhausted'

def test_executor_timeout_at_deadline_keeps_incumbent_as_budget_stop(tmp_path):
    from mrta_rect_coverage.heuristics.structural_search import StructuralExecutor
    p=tmp_path/'slow_policy.py'
    p.write_text('def search_step(features, rng):\n    while True:\n        pass\n')
    s=solver(iterations=3)
    s=PairPortfolioSolver(s.instance,config=s.config)
    k=StructuralKernel(s,StructuralExecutor(p))
    s.add_kernel('slow',k)
    s.set_pairs([('slow:destroy','slow:repair')])
    s.config.max_runtime_seconds=.01
    result=s.solve()
    assert result.termination_reason=='structural_budget'
    assert result.iterations_completed==0 and result.incomplete_iterations==1
    assert s._is_valid_full_solution(result.best_solution)
    assert s.deployment_stats['slow:destroy|slow:repair']['calls']==0
    assert k.records[-1]['status']=='budget_exhausted'

def test_destroy_feature_pricing_obeys_shared_price_cap():
    from mrta_rect_coverage.heuristics.structural_search import StructuralKernel, PairPortfolioSolver, reference_step
    s=solver(iterations=2)
    s=PairPortfolioSolver(s.instance,config=s.config)
    k=StructuralKernel(s,reference_step,price_cap=1)
    s.add_kernel('reference',k)
    s.set_pairs([('reference:destroy','reference:repair')])
    result=s.solve()
    assert result.termination_reason=='structural_budget'
    assert result.iterations_completed==0 and result.incomplete_iterations==1
    assert s._is_valid_full_solution(result.best_solution)
    row=k.records[-1]
    assert row['budget_exhausted_at']=='destroy_feature_price'
    assert row['price_requests']<=1

def test_structural_phase_cost_accounting_and_live_beam_bound():
    s=solver()
    k=StructuralKernel(s,reference_step)
    ev=s.solution_evaluator.evaluate(s.initial_solution)
    partial,removed=k.destroy(s.initial_solution,ev,4)
    k.repair(partial,removed,s.solution_evaluator.evaluate_partial(partial))
    row=k.records[-1]
    assert set(row['phase_costs'])=={'feature_construction','exact_pricing','strategy_execution','reconstruction','completion'}
    assert row['phase_calls']['strategy_execution']>0
    assert row['phase_calls']['exact_pricing']>0
    assert row['max_live_branches']<=k.width

def test_destroy_policy_delay_is_not_double_counted_as_reconstruction():
    import time
    s=solver()
    def delayed(features,rng):
        time.sleep(.03)
        return [features['routes'][0][0]]
    k=StructuralKernel(s,delayed)
    ev=s.solution_evaluator.evaluate(s.initial_solution)
    k.destroy(s.initial_solution,ev,2)
    row=k._active_record
    assert row['phase_costs']['strategy_execution']>=.025
    assert row['phase_costs']['reconstruction']<.01
