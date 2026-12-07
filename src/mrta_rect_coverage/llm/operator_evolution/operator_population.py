"""Immutable program records, active D/R pools, and shared runtime registration."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
from pathlib import Path


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def text_hash(source: str) -> str:
    return hashlib.sha256(source.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class OperatorRecord:
    operator_id: str
    role: str
    origin: str
    generation: int
    runtime_name: str
    source_path: str
    source_sha256: str
    file_sha256: str
    entrypoint: str
    parent_ids: tuple[str, ...] = ()
    conditioned_on: tuple[str, ...] = ()
    status: str = 'pending'
    description: str = ''
    provenance: str = ''

    @classmethod
    def from_dict(cls, row):
        return cls(**{**row, 'parent_ids': tuple(row.get('parent_ids', ())),
                      'conditioned_on': tuple(row.get('conditioned_on', ()))})


class OperatorPopulation:
    """Archived identities are permanent; active membership is bounded."""
    def __init__(self, capacity_per_role=5):
        if capacity_per_role < 1:
            raise ValueError('capacity must be positive')
        self.capacity_per_role = capacity_per_role
        self.records: dict[str, OperatorRecord] = {}
        self.active = {'destroy': [], 'repair': []}

    def next_id(self, role):
        prefix = {'destroy': 'D', 'repair': 'R'}[role]
        return prefix + str(1 + max((int(k[1:]) for k in self.records if k.startswith(prefix)), default=-1))

    def add(self, record):
        prefix = {'destroy': 'D', 'repair': 'R'}[record.role]
        if not record.operator_id.startswith(prefix) or not record.operator_id[1:].isdigit():
            raise ValueError('ID must match role')
        if record.operator_id in self.records:
            raise ValueError('Immutable ID already exists: ' + record.operator_id)
        if any(r.runtime_name == record.runtime_name for r in self.records.values() if r.role == record.role):
            raise ValueError('Duplicate runtime name')
        if record.generation < 0 or any(p not in self.records for p in (*record.parent_ids, *record.conditioned_on)):
            raise ValueError('Unknown lineage or invalid generation')
        if any(self.records[p].generation > record.generation for p in (*record.parent_ids, *record.conditioned_on)):
            raise ValueError('Lineage refers to future generation')
        self.records[record.operator_id] = record

    def mark_validated(self, operator_id, valid):
        record = self.records[operator_id]
        if record.status != 'pending':
            raise ValueError('Only pending records may receive initial validation')
        self.records[operator_id] = replace(record, status='validated' if valid else 'rejected')

    def set_active(self, role, ids):
        ids = list(ids)
        if role not in self.active or len(ids) != len(set(ids)) or len(ids) > self.capacity_per_role:
            raise ValueError('Invalid active membership or capacity')
        if any(self.records[i].role != role or self.records[i].status != 'validated' for i in ids):
            raise ValueError('Active programs must be validated and role-matched')
        self.active[role] = ids

    def pair(self, destroy_id, repair_id):
        d, r = self.records[destroy_id], self.records[repair_id]
        if d.role != 'destroy' or r.role != 'repair':
            raise ValueError('Expected D/R pair in that order')
        return d, r

    def to_dict(self):
        return dict(capacity_per_role=self.capacity_per_role,
                    records=[asdict(r) for r in self.records.values()],
                    active={k:list(v) for k,v in self.active.items()})

    @classmethod
    def from_dict(cls, data):
        obj = cls(data['capacity_per_role'])
        for row in data['records']:
            obj.add(OperatorRecord.from_dict(row))
        for role, ids in data['active'].items():
            obj.set_active(role, ids)
        return obj

    def source_file(self, archive_root, operator_id):
        root = Path(archive_root).resolve()
        record = self.records[operator_id]
        path = (root / record.source_path).resolve()
        if not path.is_relative_to(root) or file_hash(path) != record.file_sha256:
            raise ValueError('Archived source differs: ' + operator_id)
        return path

    def attach_pairs(self, solver, pairs, archive_root, stack, timeout_ms=1500., *, evaluation=False, proxies=None):
        """Register once per solver. Pending programs only allowed in offline evaluation.

        An optional shared worker dictionary enables warm reuse across rollouts.
        Its owning ExitStack must outlive all solvers using those workers.
        """
        from .candidate_execution import CandidateProxy
        from .candidate_security import code_sha256, validate_candidate_source
        from .persistent_candidate_execution import PersistentCandidateProxy
        import inspect
        import textwrap

        pairs = [tuple(p) for p in pairs]
        if not pairs:
            raise ValueError('Empty deployment')
        records = [r for pair in pairs for r in self.pair(*pair)]
        cache = {} if proxies is None else proxies
        for record in {r.operator_id:r for r in records}.values():
            if evaluation:
                permitted = record.status in ('pending','validated')
            else:
                permitted = record.status == 'validated' and record.operator_id in self.active[record.role]
            if not permitted:
                raise ValueError('Not eligible: ' + record.operator_id)
            path = self.source_file(archive_root, record.operator_id)
            if record.origin == 'manual':
                method = getattr(solver, record.role + '_ops')[record.runtime_name]
                if text_hash(textwrap.dedent(inspect.getsource(method)).strip()) != record.source_sha256:
                    raise ValueError('Native manual implementation changed: ' + record.operator_id)
                continue
            if record.operator_id not in cache:
                source = path.read_text(encoding='utf-8')
                if code_sha256(source) != record.source_sha256:
                    raise ValueError('Source identity differs: ' + record.operator_id)
                validate_candidate_source(source, record.role)
                proxy = PersistentCandidateProxy.from_validated(CandidateProxy(
                    path=path, operator_type=record.role, expected_code_hash=record.source_sha256,
                    timeout_ms=timeout_ms))
                stack.callback(proxy.close)
                cache[record.operator_id] = proxy
            getattr(solver, 'register_development_' + record.role)(cache[record.operator_id], name=record.runtime_name)
        names = [(d.runtime_name,r.runtime_name) for d,r in (self.pair(*p) for p in pairs)]
        solver.set_pairs(names)
        return names
