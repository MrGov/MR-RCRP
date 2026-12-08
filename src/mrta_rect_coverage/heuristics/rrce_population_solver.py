"""RRCE adapter: update destroy intensity only at population generation boundaries.

Reuses DirectDROperatorSolver / PopulationPairSolver.solve unchanged. The host
v3-independent-controller calls _initialize_population once and _select_survivors
with frozen parents and ordered offspring after each all-offspring generation.
"""
from __future__ import annotations

from functools import wraps
from .direct_operator_solver import DirectDROperatorSolver
from .rrce_destroy_intensity import DestroyIntensityState


class RRCEPopulationSolver(DirectDROperatorSolver):
    def __init__(self, *args, intensity_policy, **kwargs):
        super().__init__(*args, **kwargs)
        if self.acceptance_mode != 'all':
            raise ValueError('RRCE generation-boundary intensity requires all-offspring acceptance')
        self.intensity_policy = intensity_policy
        self.intensity_state = DestroyIntensityState(intensity_policy)
        self.intensity_history = []
        self._intensity_best = None
        self._removal_trace = []

    def _initialize_population(self):
        members, base = super()._initialize_population()
        self._intensity_best = min(x.evaluation.makespan for x in members)
        return members, base

    def _select_survivors(self, parents, offspring):
        members = super()._select_survivors(parents, offspring)
        # The initialization call has no parents. Do not count it as search.
        if not parents or self._intensity_best is None:
            return members
        start = self.intensity_state.stagnation_moves
        fraction_used = self.config.destroy_fraction
        # Offspring order is the actual evaluation order. Match the host's
        # strict global-best tolerance and count only completed children.
        improved_count = 0
        for child in offspring:
            value = child.evaluation.makespan
            improved = value + 1e-9 < self._intensity_best
            if improved:
                self._intensity_best = value
                improved_count += 1
            self.intensity_state.observe(improved)
        self.intensity_history.append(dict(
            generation=len(self.intensity_history)+1,
            completed_children=len(offspring), target_children=len(parents),
            fraction=fraction_used,
            requested_count=self.intensity_policy.count(self.instance.task_count, start),
            stagnation_before=start,
            stagnation_after=self.intensity_state.stagnation_moves,
            global_improvements=improved_count,
            next_fraction=self.intensity_state.fraction,
        ))
        # No child can see this new fraction until the next generation.
        self.config.destroy_fraction = self.intensity_state.fraction
        return members

    def solve(self):
        self.intensity_state = DestroyIntensityState(self.intensity_policy)
        self.config.destroy_fraction = self.intensity_state.fraction
        self.intensity_history = []
        self._intensity_best = None
        self._removal_trace = []
        # Only wrap after attach_pairs has verified native source hashes. Do
        # not change the underlying operators or their RNG/return values.
        originals = dict(self.destroy_ops)
        def wrap(name, fn):
            @wraps(fn)
            def traced(solution, evaluation, remove_count):
                partial, removed = fn(solution, evaluation, remove_count)
                self._removal_trace.append(dict(operator=name,
                     requested_count=remove_count, removed_count=len(removed)))
                return partial, removed
            return traced
        try:
            for name, fn in originals.items():
                self.destroy_ops[name] = wrap(name, fn)
            result = super().solve()
            # Only completed-child rows have a corresponding history entry.
            for row, removal in zip(result.iteration_history, self._removal_trace):
                row.update(requested_remove_count=removal['requested_count'],
                           actual_removed_count=removal['removed_count'])
            for row, intensity in zip(result.population_history, self.intensity_history):
                row['destroy_intensity'] = intensity
            return result
        finally:
            self.destroy_ops.update(originals)
            self.config.destroy_fraction = self.intensity_policy.base
