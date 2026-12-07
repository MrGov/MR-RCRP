"""Pair evidence, not a new solver or a combined fitness formula."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from itertools import product
import math
from statistics import mean, pstdev


def avg(values):
    values = list(values)
    return mean(values) if values else None


@dataclass(frozen=True)
class PairEvaluation:
    panel_id: str
    state_id: str
    destroy_id: str
    repair_id: str
    valid: bool
    parent_makespan: float
    makespan_pre_ls: float | None = None
    makespan_post_ls: float | None = None
    destroy_seconds: float | None = None
    repair_seconds: float | None = None
    ls_seconds: float | None = None
    worker_started: bool = False
    error: str | None = None
    evidence: str = ''

    def __post_init__(self):
        if not math.isfinite(self.parent_makespan) or self.parent_makespan <= 0:
            raise ValueError('Invalid parent makespan')
        if self.valid and any(v is None or not math.isfinite(v) or v <= 0
                              for v in (self.makespan_pre_ls,self.makespan_post_ls)):
            raise ValueError('Valid cell requires finite positive makespans')
        for value in (self.destroy_seconds,self.repair_seconds,self.ls_seconds):
            if value is not None and (not math.isfinite(value) or value < 0):
                raise ValueError('Invalid measured time')

    def gain(self, stage):
        if not self.valid:
            return None
        value = {'pre_ls':self.makespan_pre_ls, 'post_ls':self.makespan_post_ls}[stage]
        return 100 * (self.parent_makespan-value) / self.parent_makespan


class PairArchive:
    def __init__(self):
        self.panels = {}
        self.cells = {}
        self.solves = {}

    def add_panel(self, panel_id, instance_id, state_ids, metadata=None):
        state_ids = list(state_ids)
        if panel_id in self.panels or not state_ids or len(state_ids) != len(set(state_ids)):
            raise ValueError('Duplicate panel or invalid state list')
        self.panels[panel_id] = dict(instance_id=instance_id, state_ids=state_ids,
                                     metadata=metadata or {})

    def add_cell(self, row: PairEvaluation):
        if row.state_id not in self.panels[row.panel_id]['state_ids']:
            raise ValueError('Unknown panel state')
        key = (row.panel_id,row.state_id,row.destroy_id,row.repair_id)
        if key in self.cells:
            raise ValueError(f'Duplicate observation: {key}')
        self.cells[key] = row

    def add_solve(self, row):
        """One fixed pair OR an entire deployment; do not allocate its result to members."""
        key = (row['run_id'],row['instance_id'],row['seed'],row['condition'])
        if key in self.solves or not row['pairs']:
            raise ValueError(f'Duplicate/empty full solve: {key}')
        if row['comparison_eligible'] and (not row['valid'] or not math.isfinite(row['makespan']) or row['makespan'] <= 0):
            raise ValueError('Invalid eligible full solve')
        self.solves[key] = dict(row)

    def to_dict(self):
        return dict(panels=self.panels, cells=[asdict(c) for c in self.cells.values()],
                    full_solves=list(self.solves.values()))

    @classmethod
    def from_dict(cls,data):
        obj=cls()
        for k,p in data['panels'].items():
            obj.add_panel(k,p['instance_id'],p['state_ids'],p['metadata'])
        for row in data['cells']:
            obj.add_cell(PairEvaluation(**row))
        for row in data['full_solves']:
            obj.add_solve(row)
        return obj


def build_graph(population, archive, panel_id):
    """Balanced two-way residual per state on the chosen active D/R rectangle.

    Missing/failed cells remain unknown, never zero; incomplete states do not
    contribute to interactions or balanced node means. Observed edge means
    are also reported, but not comparable on different state subsets.
    No cross-panel pooling or automatic pruning in v1.
    """
    ds,rs = population.active['destroy'],population.active['repair']
    pairs=list(product(ds,rs))
    if not pairs:
        raise ValueError('Need active operators of both roles')
    states=archive.panels[panel_id]['state_ids']
    def cell(s,p): return archive.cells.get((panel_id,s,*p))
    complete=[]
    for s in states:
        group=[cell(s,p) for p in pairs]
        if all(c is not None and c.valid for c in group):
            if len({c.parent_makespan for c in group}) != 1:
                raise ValueError(f'Inconsistent common parent: {s}')
            complete.append(s)
    interactions={stage:{p:[] for p in pairs} for stage in ('pre_ls','post_ls')}
    for s in complete:
        for stage, dest in interactions.items():
            matrix={p:cell(s,p).gain(stage) for p in pairs}
            grand=mean(matrix.values())
            dm={d:mean(matrix[d,r] for r in rs) for d in ds}
            rm={r:mean(matrix[d,r] for d in ds) for r in rs}
            for d,r in pairs:
                dest[d,r].append(matrix[d,r]-dm[d]-rm[r]+grand)
    edges=[]
    for d,r in pairs:
        population.pair(d,r)
        observed=[c for s in states if (c:=cell(s,(d,r))) is not None]
        valid=[c for c in observed if c.valid]
        balanced=[cell(s,(d,r)) for s in complete]
        warm=[c for c in valid if not c.worker_started]
        e=dict(destroy_id=d,repair_id=r,planned=len(states),observed=len(observed),
               valid=len(valid),failed=len(observed)-len(valid),missing=len(states)-len(observed),
               balanced_count=len(balanced),
               mean_destroy_seconds=avg(c.destroy_seconds for c in valid if c.destroy_seconds is not None),
               mean_repair_seconds=avg(c.repair_seconds for c in valid if c.repair_seconds is not None),
               mean_ls_seconds=avg(c.ls_seconds for c in valid if c.ls_seconds is not None),
               warm_count=len(warm),
               mean_warm_dr_seconds=avg(c.destroy_seconds+c.repair_seconds for c in warm
                                       if c.destroy_seconds is not None and c.repair_seconds is not None))
        for stage in ('pre_ls','post_ls'):
            ix=interactions[stage][d,r]
            e[stage]=dict(observed_mean_gain_pct=avg(c.gain(stage) for c in valid),
                          balanced_mean_gain_pct=avg(c.gain(stage) for c in balanced),
                          balanced_mean_makespan=avg(getattr(c,'makespan_'+stage) for c in balanced),
                          interaction_mean_pp=avg(ix),
                          interaction_std_pp=pstdev(ix) if ix else None,
                          positive_interaction_rate=avg(v>1e-9 for v in ix))
        # Full-solve evidence is only attributed to an exactly fixed pair.
        fixed=[v for v in archive.solves.values() if len(v['pairs'])==1 and tuple(v['pairs'][0])==(d,r)]
        e['fixed_full_solve_records']=fixed
        e['probe_complete_valid']=bool(valid) and len(valid)==len(states)
        edges.append(e)
    nodes=[]
    for role,ids,field in (('destroy',ds,'destroy_id'),('repair',rs,'repair_id')):
        for i in ids:
            es=[e for e in edges if e[field]==i]
            scores=[e['post_ls']['balanced_mean_gain_pct'] for e in es if e['balanced_count']]
            nodes.append(dict(operator_id=i,role=role,origin=population.records[i].origin,
                              observed_partners=sum(e['observed']>0 for e in es),
                              balanced_mean_post_gain_pct=avg(scores),
                              best_balanced_post_gain_pct=max(scores) if scores else None))
    return dict(panel_id=panel_id,instance_id=archive.panels[panel_id]['instance_id'],
                complete_state_ids=complete,planned_states=len(states),
                active_destroy=list(ds),active_repair=list(rs),nodes=nodes,edges=edges,
                scope='One common panel; descriptive interaction, not causal synergy or timed fitness.',
                timing_note='D shared across R for a state; edge times are per hypothetical pair, not summed actual work. Warm excludes any worker startup.',
                full_solve_note='Portfolio results remain in PairArchive.full_solves; never attributed to individual edges.')
