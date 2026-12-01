import json
from pathlib import Path
import tempfile

from mrta_rect_coverage.experiments import structural_evolution_v3 as v3
from mrta_rect_coverage.llm.operator_evolution.schemas import GeneratedOperatorDraft
from mrta_rect_coverage.llm.runtime.config import LLMRuntimeConfig


ROOT = Path(__file__).resolve().parents[1]
MOCK_CODE = 'def score_destroy_candidate(candidate, context):\n    """Test: prefer singletons; ties use enumeration order."""\n    return -candidate["size"]\n\ndef score_repair_option(option, branch_context, global_context):\n    """Test: prefer the smallest exact destination cost."""\n    return -option["cost"]\n'


class MockProvider:
    last_call_metadata = {"mock": True}

    def __init__(self, *args, **kwargs):
        pass

    def generate_operator_candidates(self, prompt, *, n, operator_type, round_id):
        return [GeneratedOperatorDraft(
            operator_id="mock_candidate", operator_type=operator_type,
            round_id=round_id, name="mock_candidate", description="test candidate",
            source=MOCK_CODE, code=MOCK_CODE, module_filename="mock_candidate.py",
        )]

    def revise_operator_candidates(self, prompt, parents, *, n, operator_type, round_id):
        return self.generate_operator_candidates(
            prompt, n=n, operator_type=operator_type, round_id=round_id)


def test_v3_mock_candidate_runs_behavior_racing_finalize_and_cache_resume(monkeypatch):
    monkeypatch.setattr(v3, "load_from_env", lambda: LLMRuntimeConfig(
        provider="langchain", model="mock-model", max_retries=0))
    monkeypatch.setattr(v3, "build_langchain_chat_model", lambda runtime: object())
    monkeypatch.setattr(v3, "LangChainOperatorEvolutionProvider", MockProvider)

    tmp_parent = ROOT / "tmp"
    tmp_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="v3_mock_", dir=tmp_parent) as temp:
        temp_root = Path(temp)
        output = temp_root / "run"
        config = json.loads(
            (ROOT / "configs/structural_evolution_population_v3_debug.json")
            .read_text(encoding="utf-8"))
        config.update(
            output_dir=output.relative_to(ROOT).as_posix(),
            rounds=1,
            children_per_round=1,
            max_requests=1,
            seconds_per_task=0.01,
        )
        config_path = temp_root / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")

        controller = v3.EvolutionV3(config_path)
        source_hashes = v3.read(output / "source_hashes.json")
        assert tuple(source_hashes) == v3.SOURCE_FILES
        assert controller._protocol_digest == v3.stable_hash({
            "config": config, "source_hashes": source_hashes,
        })
        controller.run()

        archive = v3.read(output / "archive.json")
        race = v3.read(output / "racing/round_1_race.json")
        assert archive["r1_c1"]["evaluation_status"] == "fully_evaluated"
        assert v3.read(output / "behavior/r1_c1.json")["valid"] is True
        assert race["finished"] is True
        assert race["completed_instances"] == [controller.entries["development"][0]["instance_id"]]
        assert (output / "freeze.json").is_file()
        assert (output / "summary_v3.json").is_file()

        resumed = v3.EvolutionV3(config_path, resume=True)
        before = resumed.block_cache.hits
        entry = resumed.entries["development"][0]
        pair = [resumed.archive["r1_c1"]["pair"]]
        row = resumed._block("r1_c1", entry, config["seeds"][0], pair,
                             role="development")
        assert row["valid"] is True
        assert resumed.block_cache.hits == before + 1
