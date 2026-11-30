# Archive

This directory preserves retired experiment code, configurations, and tests for provenance. Archived code is not an active solver entry point. Experiment outputs, generated candidate source, manifests, `.env`, and the Git repository remain in their original locations.

- `legacy_evolution_v2/`: the former V2 controller and Study implementation.
- `legacy_experiments/`: numbered E-series and other retired experiment runners, helper scripts, and bounded-search research code.
- `legacy_tests/`: tests tied to retired experiments or missing frozen historical output artifacts.
- `legacy_configs/`: V1/V2, operator-evolution, and old structural experiment configurations.

The active algorithm package has one upper-level controller, `structural_evolution_v3.py`, and the standalone `racing.py` module. Independent baseline and dataset utilities remain available. Use the repository README for current commands.
