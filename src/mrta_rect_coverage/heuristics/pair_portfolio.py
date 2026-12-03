"""Pair-level adaptive operator portfolio used by Population LNS."""
from __future__ import annotations

from .alns_solver import ALNSSolver, OperatorRecord


class PairPortfolioSolver(ALNSSolver):
    """Reuse the production ALNS loop with credit ONLY for deployed pair actions."""
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.pairs=[]
        self.deployment_stats={}
        self.pair_weights={}
        self._pair_segment={}

    def add_kernel(self,name,kernel):
        for group,fn in [('destroy',kernel.destroy),('repair',kernel.repair)]:
            key=f'{name}:{group}'
            getattr(self,f'{group}_ops')[key]=fn
            getattr(self,f'{group}_weights')[key]=1.
            self.operator_stats[group][key]=OperatorRecord()
            self.segment_stats[group][key]=OperatorRecord()
            self.operator_time_stats[group][key]=[0.,0.]
            self.segment_time_stats[group][key]=[0.,0.]

    def set_pairs(self,pairs):
        self.pairs=list(dict.fromkeys(tuple(p) for p in pairs))
        if not self.pairs or any(d not in self.destroy_ops or r not in self.repair_ops for d,r in self.pairs):
            raise ValueError('deployment contains unknown/empty pairs')
        self.deployment_stats={self.key(p):dict(attempts=0,calls=0,reward=0.,accepted=0,best=0) for p in self.pairs}
        self.pair_weights={k:1. for k in self.deployment_stats}
        self._pair_segment={k:[0.,0] for k in self.deployment_stats}

    @staticmethod
    def key(pair): return '|'.join(pair)

    def _select_operators(self,context):
        untried=[p for p in self.pairs if not self.deployment_stats[self.key(p)]['calls']]
        if untried: pair=self.rng.choice(untried)
        elif self.rng.random()<.1: pair=self.rng.choice(self.pairs)
        else: pair=self.rng.choices(self.pairs,weights=[self.pair_weights[self.key(p)] for p in self.pairs])[0]
        self._selected_pair=self.key(pair)
        self.deployment_stats[self._selected_pair]['attempts']+=1
        self._last_selection_action=self._selected_pair
        return *pair,'portfolio'

    def _update_operator_stats(self,group,name,reward):
        self.operator_stats[group][name].uses+=1
        if group=='repair':
            rec=self.deployment_stats[self._selected_pair]
            rec['calls']+=1; rec['reward']+=reward
            rec['accepted']+=int(reward>0); rec['best']+=int(reward>=8)
            seg=self._pair_segment[self._selected_pair]; seg[0]+=reward; seg[1]+=1

    def _update_weights(self):
        alpha=self.config.reaction_factor
        for key,(score,uses) in self._pair_segment.items():
            if uses: self.pair_weights[key]=max(.1,(1-alpha)*self.pair_weights[key]+alpha*score/uses)
            self._pair_segment[key]=[0.,0]

    def solve(self):
        if not self.pairs: raise ValueError('set deployment before solve')
        result=super().solve()
        for h in result.iteration_history:
            h['pair_reward']=h['score_effective']
            h['destroy_reward']=h['repair_reward']=0.
            h['reward_attribution']={'pair':h['selection_action'],'members':'not_attributed'}
        return result
