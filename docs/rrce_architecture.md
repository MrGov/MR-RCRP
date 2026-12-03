# RRCE Architecture and Upgrade Status

**Baseline:** Git branch `refactor/v3-independent-controller`, commit
`c9dbbf3f7fdd22b8151b8910b649fade322ede46` (2026-12-03).

## 1. Research architecture

RRCE is organized as three cooperating layers:

1. **Upper-level operator evolution.** Maintain separate Destroy and Repair
   populations. LLM generates complete executable Python operators. Evolution
   includes within-role mutation/crossover, cross-pair cooperative crossover,
   fixed-D/refine-R and fixed-R/refine-D operations, and execution-guided repair.
2. **Compatibility layer.** Maintain a pair archive and a weighted bipartite
   graph between Destroy and Repair operators. Edges record pair performance,
   interaction, evaluation count, variability and execution cost. A sparse graph
   is a later scaling decision; the current 3x3 evidence should remain complete.
3. **Lower-level optimization.** Use the existing Population LNS and Priced LS.
   Each child selects a complete D/R pair from the allowed pair portfolio.
   Online search reward updates pair weights. Search feedback is saved for the
   next upper-level evolution batch; LLM is not called inside lower-level LNS.

The scientific value is not assumed. Pair complementarity, graph-guided selection
and upper/lower feedback must be tested against matched baselines.

## 2. Current implementation boundary

Implemented and retained:

- MR-RCRP model, exact Route-DP evaluation and incremental pricing.
- Existing ALNS and Population LNS.
- Generation-Atomic time boundary: once a generation starts, all frozen parents
  receive a child and survivor selection completes before the deadline is checked.
- Complete Direct D/R generation, candidate validation and persistent execution.
- Direct D/R Smoke and 3x3 Cross Probe.
- Basic `PairPortfolioSolver`: untried-pair exploration, pair-level roulette,
  10% random exploration and segment reward updates.

Not implemented yet:

- A formal operator-population manager and lineage-aware EA.
- A persistent pair archive with a compatibility graph.
- Interaction-aware graph priors for lower-level pair selection.
- Joint crossover and fixed-role refinement as a complete EA loop.
- A full upper/lower evolution-feedback cycle.

## 3. Implementation sequence

1. **Portfolio validation (current package):** compare Manual fixed pair, Cross-Probe-leading Novel fixed pair, three native pairs, and all nine cross pairs under the same Population LNS configuration.
2. **Compatibility graph:** persist node/edge records from balanced Cross Probe data. Keep Pair Fitness and Interaction as separate fields.
3. **Graph-aware pair selection:** compare equal-initialized Pair Roulette against graph-informed initial weights and controlled exploration.
4. **Operator co-evolution:** add separate D/R populations, lineage, mutation, within-role crossover, cooperative pair crossover and fixed-role refinement.
5. **Execution-guided feedback:** repair execution failures only; poor fitness is handled by selection/reproduction, not manual code edits.
6. **Multi-instance evaluation:** expand the development set only after the single-instance implementation is stable. Validation/test splits retain their declared roles.

## 4. Current Portfolio v1 experiment

Four conditions are predeclared:

| Condition | Allowed pairs | Purpose |
|---|---|---|
| `manual_fixed` | Manual D0/R0 | Lower-level reference |
| `novel_fixed` | Novel D2/R2 | Fixed pair selected from the current Cross Probe |
| `native_pair_portfolio` | D0R0, D1R1, D2R2 | Adaptive selection among native pairs |
| `full_cross_pair_portfolio` | All nine D/R combinations | Adaptive cross-parent pair selection |

The two portfolio arms use the existing equal-initial-weight `PairPortfolioSolver`.
This first experiment does **not** use compatibility-graph interaction priors.
It does not call an LLM, add instances or seeds, or change the LS implementation.

The nominal search budget remains 20 seconds per condition, checked only between
complete generations. Population initialization is outside the current solver's
search timer and is reported separately. Budget overshoot is reported.

A condition is invalid for ranking if a generation is incomplete, exact
verification fails, an operator fallback occurs, or any allowed pair is never
sampled. Preserve invalid rows in the output.

## 5. Repository organization decisions

- Keep `core/`, `alns_solver.py`, `population_alns.py`, Priced LS, Route-DP and
  incremental pricing as the validated MRTA solving core.
- Move `DirectDROperatorSolver` out of the experiment script into
  `heuristics/direct_operator_solver.py`.
- Move `PairPortfolioSolver` out of the mixed `structural_search.py` module into
  `heuristics/pair_portfolio.py`; keep a compatibility re-export from
  `structural_search.py`.
- Keep Direct D/R generation and Cross Probe source as reproducible experiment
  entry points. The Portfolio runner is placed under `experiments/rrce/`.
- Keep old Score Policy/V3 experiments and their dependencies frozen in place
  for now. They are not the current Direct D/R development path. Do not delete
  them until their import and test dependencies have been migrated deliberately.
- Move `.bak` and `.rrce-backup` files out of `src/` into
  `archive/source_backups/`; retain their bytes.

## 6. Interpretation boundary

The current 3x3 Cross Probe is one instance, one seed and ten correlated frozen
states. It is a mechanism diagnostic, not independent generalization evidence.
The four Portfolio conditions are also a single-instance, single-seed Debug.
No superiority or generalization claim follows from this stage.
