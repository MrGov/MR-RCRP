"""Opt-in warm processes for frozen development operators (Proposed-vNext).

Reuses the original bounded worker, including hash/AST checks, fresh candidate
module, output bounds and DP counters on EVERY call. Arguments/results still
cross a process boundary. Timeout/error discards the worker. Trusted Python
imports remain warm; process lifetime isolation differs from the original
per-call process. This is timeout-only isolation, not an OS security sandbox.
Use only for explicitly reviewed, hash-bound stateless operators. The gap
revision runner separately checks its reviewed source allowlist before use.
"""
from __future__ import annotations

import multiprocessing
import pickle
from multiprocessing.reduction import ForkingPickler
import sys
import warnings
from dataclasses import dataclass, field
from time import perf_counter

from .candidate_execution import CandidateProxy, CandidateExecutionResult, _candidate_worker, _terminate

IDENTITY = 'timeout_only_warm_process_vnext'


class _BorrowedConnection:
    def __init__(self, connection):
        self.connection = connection
    def send(self, value):
        self.connection.send(value)
    def recv(self):
        return self.connection.recv()
    def close(self):
        # The original worker closes its per-call view, not the host connection.
        pass


def _warm_worker(connection, path, operator_type, max_output_chars, expected_hash):
    from ...core.dp_evaluator import RouteDPEvaluator
    original_evaluate = RouteDPEvaluator.evaluate_route
    original_warning = warnings.showwarning
    module_name = f'isolated_operator_{__import__("pathlib").Path(path).stem}_{multiprocessing.current_process().pid}'
    try:
        connection.send(('host_ready', ''))
        while connection.recv() == 'call':
            try:
                _candidate_worker(_BorrowedConnection(connection), path, operator_type,
                                  max_output_chars, expected_hash)
            finally:
                # No candidate namespace or nested DP instrumentation survives.
                RouteDPEvaluator.evaluate_route = original_evaluate
                warnings.showwarning = original_warning
                sys.modules.pop(module_name, None)
    except (EOFError, OSError):
        pass
    finally:
        connection.close()


@dataclass
class PersistentCandidateProxy(CandidateProxy):
    _process: object = field(default=None, init=False, repr=False)
    _connection: object = field(default=None, init=False, repr=False)
    process_starts: int = field(default=0, init=False)

    @classmethod
    def from_validated(cls, proxy):
        return cls(proxy.path, proxy.operator_type, proxy.expected_code_hash,
                   proxy.timeout_ms, proxy.max_output_chars, proxy.import_timeout_s)

    def close(self):
        if self._process is not None:
            _terminate(self._process)
            self._process.join(timeout=.2)
            self._process.close()
            self._process = None
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def execute(self, args, *, timeout_ms):
        wall = perf_counter()
        startup_ms = 0.0
        validation_ms = 0.0
        stages = {k: 0.0 for k in ("worker_startup", "source_hash_check", "source_validation",
            "compile", "namespace_setup", "input_serialize", "input_send", "policy",
            "return_wait", "return_deserialize")}
        def outcome(status, *, runtime=0., message='', response=None):
            data = response or ()
            success = status == 'success'
            return CandidateExecutionResult(status=status, runtime_ms=runtime,
                result=data[1] if success else None, error_message=message,
                executor_identity=IDENTITY, wall_time_ms=(perf_counter()-wall)*1000,
                stdout=str(data[2]) if len(data)>2 else '', stderr=str(data[3]) if len(data)>3 else '',
                stdout_truncated=bool(data[4]) if len(data)>4 else False,
                stderr_truncated=bool(data[5]) if len(data)>5 else False,
                route_dp_calls=data[6].get('calls',0) if success and len(data)>6 else 0,
                route_dp_cache_misses=data[6].get('cache_misses',0) if success and len(data)>6 else 0,
                startup_ms=startup_ms, validation_import_ms=validation_ms,
                execution_stages=data[7] if success and len(data)>7 else stages)
        if not self.expected_code_hash:
            return outcome('source_hash_missing', message='Expected source hash required')
        try:
            if self._process is None or not self._process.is_alive():
                self.close()
                context = multiprocessing.get_context('spawn')
                self._connection, child = context.Pipe()
                self._process = context.Process(target=_warm_worker, args=(child,str(self.path),
                    self.operator_type,self.max_output_chars,self.expected_code_hash),daemon=True)
                self._process.start(); child.close(); self.process_starts += 1
                if not self._connection.poll(self.import_timeout_s):
                    self.close()
                    return outcome('timeout', message='Candidate host import timed out')
                if self._connection.recv()[0] != 'host_ready':
                    raise RuntimeError('Unexpected host handshake')
                startup_ms = (perf_counter()-wall)*1000
                stages["worker_startup"] = startup_ms
            validation_started = perf_counter()
            self._connection.send('call')
            if not self._connection.poll(self.import_timeout_s):
                self.close()
                return outcome('timeout', message='Candidate import timed out')
            ready = self._connection.recv()
            validation_ms = (perf_counter()-validation_started)*1000
            if len(ready) > 2:
                stages.update(ready[2])
            if ready[0] != 'ready':
                self.close()
                return outcome(str(ready[0]), message=str(ready[1]), response=ready)
            started = perf_counter()
            stage_started = perf_counter()
            payload = ForkingPickler.dumps(('run', tuple(args)))
            stages['input_serialize'] = (perf_counter()-stage_started)*1000
            stage_started = perf_counter()
            self._connection.send_bytes(payload)
            stages['input_send'] = (perf_counter()-stage_started)*1000
            stage_started = perf_counter()
            if not self._connection.poll(max(0.,timeout_ms/1000)):
                self.close()
                stages['return_wait'] = (perf_counter()-stage_started)*1000
                return outcome('timeout', runtime=(perf_counter()-started)*1000,
                               message=f'Candidate exceeded {timeout_ms:g} ms timeout')
            response_payload = self._connection.recv_bytes()
            stages['return_wait'] = (perf_counter()-stage_started)*1000
            stage_started = perf_counter()
            try:
                response = ForkingPickler.loads(response_payload)
            except (ImportError, AttributeError, pickle.UnpicklingError) as exc:
                stages['return_deserialize'] = (perf_counter()-stage_started)*1000
                runtime = (perf_counter()-started)*1000
                self.close()
                # Candidate-defined result classes exist only in the worker's
                # isolated module. Never import that generated module in the host.
                if isinstance(exc, ImportError) and not (getattr(exc, 'name', '') or '').startswith('isolated_operator_'):
                    return outcome('runtime_error', runtime=runtime,
                                   message=f'Candidate process communication failed during result decoding: {type(exc).__name__}: {exc}')
                hint = {
                    'destroy': 'Import DestroyResult from mrta_rect_coverage.llm.operator_evolution.protocols and MultiRobotSolution from mrta_rect_coverage.core.models; return the project types with plain lists of integer task IDs and a string note.',
                    'repair': 'Import RepairResult from mrta_rect_coverage.llm.operator_evolution.protocols and MultiRobotSolution from mrta_rect_coverage.core.models; return the project types with plain lists of integer task IDs and a string note.',
                }.get(self.operator_type, 'Return the declared project result type with serializable fields.')
                return outcome('invalid_result', runtime=runtime,
                               message=f'Candidate result cannot be deserialized: {type(exc).__name__}: {exc}. {hint} Do not define replacement result or solution classes in candidate source.')
            stages['return_deserialize'] = (perf_counter()-stage_started)*1000
            runtime = (perf_counter()-started)*1000
            if response[0] != 'success':
                self.close()
                return outcome('runtime_error',runtime=runtime,message=str(response[1]),response=response)
            if len(response) > 7:
                stages.update(response[7])
            response = (*response[:7], stages)
            return outcome('success', runtime=runtime, response=response)
        except (EOFError, OSError, RuntimeError) as exc:
            self.close()
            return outcome('runtime_error',message=f'Candidate process communication failed: {exc}')
