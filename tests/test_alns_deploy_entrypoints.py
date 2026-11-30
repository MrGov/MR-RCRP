import argparse

import pytest

from scripts.run_alns_deploy import run


def test_historical_r4_mode_is_not_an_active_deployment_entry(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("instance_path: unused.txt\nsolver: {}\n", encoding="utf-8")
    args = argparse.Namespace(
        config=str(config), mode="r4_c2",
        seconds_per_task=None, psize=None, population_acceptance=None,
        output_dir=None,
    )

    with pytest.raises(ValueError, match="不支持的 mode"):
        run(args)
