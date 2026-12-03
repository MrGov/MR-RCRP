# MR-RCRP Research Solver

The current research development path is **RRCE Direct D/R**: LLM-generated complete Destroy/Repair programs are validated and cross-probed, then evaluated in Population-ALNS pair portfolios. The earlier V3 Score Policy controller remains frozen historical code. The exact Route-DP evaluator, incremental pricing and existing Population LNS remain the solving core.

## Run the baseline

From this project directory with Python 3.11+ and dependencies installed:

```powershell
$env:PYTHONPATH='src'
python -m mrta_rect_coverage.main --config configs/default.yaml
```

## Reproduce the frozen V3 controller without model calls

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

- `src/mrta_rect_coverage/experiments/direct_dr_evolution_v1.py`: Direct D/R generation and initial evaluation.
- `src/mrta_rect_coverage/experiments/rrce/portfolio.py`: adaptive multi-pair Population LNS validation.
- `src/mrta_rect_coverage/experiments/structural_evolution_v3.py`: frozen V3 Score Policy controller retained for historical reproducibility.
- `src/mrta_rect_coverage/experiments/racing.py`: independent block cache and statistical racing utilities.
- `src/mrta_rect_coverage/experiments/benchmark_runner.py` and `dataset_protocol.py`: standalone baseline and dataset utilities.
- `src/mrta_rect_coverage/heuristics/`: current ALNS and Population-ALNS solvers.
- `src/mrta_rect_coverage/core/`: model, evaluator, Route-DP, pricing, and state generation.
- `src/mrta_rect_coverage/llm/`: provider, prompt, source security, and candidate execution modules.
- `archive/`: historical experiment implementations, tests, and configurations kept for provenance.

Read [`docs/README.md`](docs/README.md), then [`docs/research_positioning.md`](docs/research_positioning.md), [`docs/program_status_and_design.md`](docs/program_status_and_design.md), and [`docs/modeling_decisions.md`](docs/modeling_decisions.md). Historical outputs, generated candidate source, manifests, and failed candidate records remain research data and are not part of code cleanup.


## RRCE Direct D/R Portfolio v1

The current Direct D/R development path generates complete Destroy/Repair programs, validates them, cross-probes their combinations, and evaluates fixed and adaptive pair portfolios with Population LNS. The earlier V3 Score Policy controller remains available as frozen historical code.

After preparing Direct D/R candidates and completing Smoke and the 90/90 Cross Probe, run the four-condition Portfolio validation:

```powershell
$env:PYTHONPATH='src'
python -m mrta_rect_coverage.experiments.rrce.portfolio --source outputs/direct_dr_evolution_v1 --cross outputs/direct_dr_cross_001 --output outputs/rrce_portfolio_v1_001
```

See [`docs/rrce_architecture.md`](docs/rrce_architecture.md) for the current upgrade boundary and the steps not yet implemented.
