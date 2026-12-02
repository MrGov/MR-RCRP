"""Unit tests for the experimental protocol; no solver or API required."""
from dataclasses import dataclass
from types import SimpleNamespace as NS
import random

import pytest

from mrta_rect_coverage.experiments.rrce_cross_probe import (
    interaction, probe_state, sample_states, summarize,
)


def test_interaction_example():
    # Parent 2600; output costs 2400, 2500, 2480, 2350.
    result = interaction([[200, 100], [120, 250]])
    assert result[0] == [57.5, -57.5]
    assert result[1] == [-57.5, 57.5]


def rows_for(inst, state, matrix):
    return [dict(instance_id=inst, state_id=state, destroy=d, repair=r,
                 valid=True,gain=matrix[i][j])
            for i,d in enumerate('ab') for j,r in enumerate('ab')]


def test_reversal_and_incomplete_exclusion():
    rows = rows_for('I','s1',[[.2,.1],[.12,.25]])
    broken = rows_for('I','s2',[[100.,100.],[100.,100.]])
    broken[-1]['valid'] = False
    s = summarize(rows+broken,['a','b'])
    assert s['complete_states'] == 1
    assert s['valid_cells'] == 7
    assert s['mean_gain'] == [[.2,.1],[.12,.25]]
    assert s['rank_reversals'][0]['count'] == 1
    assert s['incomplete_states'] == [{'instance_id':'I','state_id':'s2'}]
    assert summarize(broken,['a','b'])['mean_gain'] is None


def test_equal_instance_weight():
    rows = rows_for('A','s1',[[.2,.2],[.2,.2]])
    rows += rows_for('B','s1',[[.4,.4],[.4,.4]])
    rows += rows_for('B','s2',[[.4,.4],[.4,.4]])
    assert summarize(rows,['a','b'])['mean_gain'][0][0] == pytest.approx(.3)


@dataclass
class Solution:
    routes: list


class Evaluator:
    def evaluate(self, sol):
        costs = [float(sum(r)) for r in sol.routes]
        return NS(makespan=max(costs),per_robot_costs=costs,
                  route_evaluations=[NS(route_task_ids=r,chosen_state_ids=[i]*len(r))
                                     for i,r in enumerate(sol.routes)])
    evaluate_partial = evaluate


class Solver:
    def __init__(self):
        self.rng = random.Random(1)
        self.config = NS(destroy_fraction=.25)
        self.instance = NS(task_count=4)
        self.solution_evaluator = Evaluator()
    def _is_valid_full_solution(self,s):
        return sorted(t for r in s.routes for t in r)==[1,2,3,4]
    def _is_valid_destroy_partition(self,p,s,removed):
        return sorted([t for r in s.routes for t in r]+removed)==[1,2,3,4]
    def _initialize_population(self):
        sols = [Solution([[1,2],[3,4]]),Solution([[1,3],[2,4]]),Solution([[1,4],[2,3]])]
        return [NS(solution=s,evaluation=self.solution_evaluator.evaluate(s)) for s in sols],0
    def _perturb(self, sol, moves):
        r = [1,2,3,4]; self.rng.shuffle(r)
        return Solution([r[:2],r[2:]])


class Kernel:
    destroyed = []
    repaired = []
    def __init__(self,s,p,*,width,price_cap):
        self.s,self.p,self.width,self.price_cap=s,p,width,price_cap
        self.events,self.records=[],[]
        self._active_record=None
    def destroy(self,parent,before,target):
        assert target==1
        self.destroyed.append(self.p)
        self.s.rng.random()
        removed = parent.routes[0].pop(0 if self.p=='a' else 1)
        self._active_record={'price_requests':3,'status':'running','policy_calls':1}
        return parent,[removed]
    def repair(self,partial,removed,partial_eval):
        self.repaired.append((self.p,[r[:] for r in partial.routes],removed[:],
                              self._active_record['price_requests'],self.s.rng.random()))
        assert self._active_record['price_requests']==3
        self._active_record['price_requests'] += 4
        partial.routes[0 if self.p=='a' else 1].append(removed.pop())
        self.records.append({**self._active_record,'status':'complete'})
        return partial


def test_destroy_reused_repair_isolated():
    Kernel.destroyed.clear(); Kernel.repaired.clear()
    s=Solver(); p=Solution([[1,2],[3,4]])
    rows=probe_state(s,p,{'a':'a','b':'b'},Kernel,width=3,price_cap=7,seed=42)
    assert Kernel.destroyed==['a','b']
    assert len(rows)==4 and all(r['valid'] for r in rows)
    assert p.routes==[[1,2],[3,4]]
    for i in (0,2):
        a,b=Kernel.repaired[i:i+2]
        assert a[1:]==b[1:]  # same partial, removed list, price prefix, RNG
    assert [r['migration_rate'] for r in rows]==[0.,1.,0.,1.]
    assert all(r['repair_prices']==4 and r['record']['price_requests']==7 for r in rows)


def test_failure_is_not_a_numeric_penalty():
    class Broken(Kernel):
        def repair(self,*args):
            if self.p=='b': raise RuntimeError('synthetic failure')
            return super().repair(*args)
    rows=probe_state(Solver(),Solution([[1,2],[3,4]]),{'a':'a','b':'b'},Broken,width=3,price_cap=7,seed=42)
    assert len(rows)==4
    assert sum(r['valid'] for r in rows)==2
    assert all('gain' not in r for r in rows if not r['valid'])


def test_state_panel_repeatable_and_distinct():
    p=Solution([[1,2],[3,4]])
    a=sample_states(Solver(),p,5,42)
    b=sample_states(Solver(),p,5,42)
    assert a==b
    assert len({tuple(sorted(map(tuple,s.routes))) for s,_ in a})==5
    assert a[0][1]=='manual_final'
