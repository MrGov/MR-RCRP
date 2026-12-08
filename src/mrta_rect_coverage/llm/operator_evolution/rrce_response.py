"""RRCE-only Strategy + Code response protocol; reuse existing API transport.

No JSON-escaped Python, no new client or retry policy. Preserve the raw response
and original provider usage metadata. Source validation remains in the engine.
"""
from __future__ import annotations

import re


_FENCE = re.compile(r'(?ims)^[ \t]*```(?:python|py)?[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*\r?$')


def parse_strategy_code(raw, role):
    if role not in ('destroy', 'repair'):
        raise ValueError('Invalid RRCE role')
    entry = re.compile(r'(?m)^def\s+' + role + r'\s*\(')
    blocks = list(_FENCE.finditer(raw))
    matches = [m for m in blocks if entry.search(m.group(1))]
    if len(matches) != 1:
        raise ValueError('Expected one complete Python block with the requested entry point')
    match = matches[0]
    code = match.group(1).strip() + '\n'
    # Keep the LLM's real description rather than the legacy generic fence label.
    prefix = raw[:match.start()].strip()
    prefix = re.sub(r'(?im)^\s*(?:#{1,6}\s*)?\*{0,2}CODE\s*:?\*{0,2}\s*$', '', prefix).strip()
    strategy = re.search(r'(?is)(?:^|\n)\s*(?:#{1,6}\s*)?\*{0,2}STRATEGY\s*:?\*{0,2}\s*:?\s*(.*)', prefix)
    description = ' '.join((strategy.group(1) if strategy else prefix).split())
    # An omitted description must not waste an otherwise usable program.
    return description[:1000] or f'LLM-generated {role} (strategy omitted)', code


class StrategyCodeProvider:
    """Adapt just this experiment's existing LangChain provider.

    _invoke and _save_raw are the verified host transport hooks; no changes to
    legacy JSON-based algorithms. Exceptions propagate to engine checkpointing.
    """
    def __init__(self, provider):
        self.provider = provider

    @property
    def last_call_metadata(self):
        return self.provider.last_call_metadata

    def generate_operator_candidates(self, prompt, n, operator_type, round_id):
        from .schemas import GeneratedOperatorDraft
        if n != 1:
            raise ValueError('RRCE Strategy + Code generates one program per request')
        raw = self.provider._invoke(prompt)
        self.provider._save_raw(raw, operator_type, round_id, 'generate')
        try:
            description, code = parse_strategy_code(raw, operator_type)
        except ValueError as exc:
            self.last_call_metadata.update(raw_response_candidate_count=None,
                parsed_candidate_count=0, parse_failure_count=1, parse_error=str(exc))
            return []
        oid = f'{operator_type}_r{round_id:03d}_000'
        self.last_call_metadata.update(raw_response_candidate_count=1,
            parsed_candidate_count=1, parse_failure_count=0, parse_error=None)
        return [GeneratedOperatorDraft(operator_id=oid, operator_type=operator_type,
                    round_id=round_id, name=oid, description=description,
                    source='langchain', code=code, module_filename=f'{oid}.py')]
