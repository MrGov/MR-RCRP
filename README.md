# MR-RCRP Research Solver

The active research pipeline has one upper-level controller, **V3 LLM Evolution + Statistical Racing**, and one lower-level solver, **Population-ALNS**. Candidate programs are checked for source safety and behavior before racing; the exact Route-DP evaluator and existing search safeguards remain in the solving path.

## Run the baseline

From this project directory with Python 3.11+ and dependencies installed:

```powershell
$env:PYTHONPATH='src'
python -m mrta_rect_coverage.main --config configs/default.yaml
```

## Run V3 without model calls

```powershell
$env:PYTHONPATH='src'
python -m mrta_rect_coverage.experiments.structural_evolution_v3 --config configs/structural_evolution_population_v3_debug.json --prepare
python -m mrta_rect_coverage.experiments.structural_evolution_v3 --config configs/structural_evolution_population_v3_debug.json --preview
python -m mrta_rect_coverage.experiments.structural_evolution_v3 --config configs/structural_evolution_population_v3_debug.json --smoke
python -m mrta_rect_coverage.experiments.structural_evolution_v3 --config configs/structural_evolution_population_v3_debug.json --race-selftest
```

`--resume` runs the configured evolution and may call the configured LLM provider. Use it only for an explicitly approved real-provider run. `--report` reads an existing frozen run. `--retry-failed` is an explicit option for `--resume` that preserves prior failed block records.

## Run Population-ALNS directly

```powershell
python scripts/run_alns_deploy.py --config configs/population_alns.yaml --mode population_manual_pairs --seconds-per-task 0.01
```

The command writes a new run beneath the configured `outputs/` directory. It never overwrites an existing run.

## Debugging

The three maintained VS Code launch entries cover the baseline, direct Population-ALNS, and V3. The V3 entry offers five no-call modes and `--resume`, which may call the configured LLM provider. See [`.vscode/launch.json`](.vscode/launch.json). V3 also supports `--retry-failed` with `--resume` from the terminal.

## Project structure and evidence

- `src/mrta_rect_coverage/experiments/structural_evolution_v3.py`: sole upper-level algorithm controller.
- `src/mrta_rect_coverage/experiments/racing.py`: independent block cache and statistical racing utilities.
- `src/mrta_rect_coverage/experiments/benchmark_runner.py` and `dataset_protocol.py`: standalone baseline and dataset utilities.
- `src/mrta_rect_coverage/heuristics/`: current ALNS and Population-ALNS solvers.
- `src/mrta_rect_coverage/core/`: model, evaluator, Route-DP, pricing, and state generation.
- `src/mrta_rect_coverage/llm/`: provider, prompt, source security, and candidate execution modules.
- `archive/`: historical experiment implementations, tests, and configurations kept for provenance.

Read [`docs/README.md`](docs/README.md), then [`docs/research_positioning.md`](docs/research_positioning.md), [`docs/program_status_and_design.md`](docs/program_status_and_design.md), and [`docs/modeling_decisions.md`](docs/modeling_decisions.md). Historical outputs, generated candidate source, manifests, and failed candidate records remain research data and are not part of code cleanup.
