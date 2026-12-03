"""Shared loading and registration for complete Direct D/R operators."""
from __future__ import annotations

import json
from pathlib import Path

from .candidate_execution import CandidateProxy
from .candidate_security import code_sha256, validate_candidate_source
from .persistent_candidate_execution import PersistentCandidateProxy

GENERATED_NAMES = {
    "destroy_seeded": "llm_destroy_seeded",
    "destroy_novel": "llm_destroy_novel",
    "repair_seeded": "llm_repair_seeded",
    "repair_novel": "llm_repair_novel",
}
REQUIRED_CANDIDATES = tuple(GENERATED_NAMES)


def load_direct_candidate_proxies(
    source_dir: Path,
    project_root: Path,
    timeout_ms: float,
) -> dict[str, PersistentCandidateProxy]:
    """Load the four frozen Direct D/R v1 sources with manifest/hash checks."""
    source_dir = Path(source_dir).resolve()
    project_root = Path(project_root).resolve()
    manifest_path = source_dir / "candidates.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing Direct D/R candidate manifest: {manifest_path}")

    records = json.loads(manifest_path.read_text(encoding="utf-8"))
    missing = sorted(set(REQUIRED_CANDIDATES) - set(records))
    if missing:
        raise ValueError(f"Missing required Direct D/R candidates: {missing}")

    proxies: dict[str, PersistentCandidateProxy] = {}
    try:
        for key in REQUIRED_CANDIDATES:
            record = records[key]
            operator_type = key.split("_", 1)[0]
            if record.get("operator_type") != operator_type:
                raise ValueError(f"{key}: operator type differs from the manifest key")

            path = (project_root / record["path"]).resolve()
            if not path.is_relative_to(project_root) or not path.is_file():
                raise ValueError(f"{key}: candidate path is missing or outside project root: {path}")

            source = path.read_text(encoding="utf-8")
            actual_hash = code_sha256(source)
            if actual_hash != record.get("sha256"):
                raise ValueError(f"{key}: source hash differs from candidates.json")
            if record.get("file_sha256"):
                import hashlib
                actual_file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                if actual_file_hash != record["file_sha256"]:
                    raise ValueError(f"{key}: file-byte hash differs from candidates.json")

            validate_candidate_source(source, operator_type)
            cold_proxy = CandidateProxy(
                path=path,
                operator_type=operator_type,
                expected_code_hash=actual_hash,
                timeout_ms=timeout_ms,
            )
            proxies[key] = PersistentCandidateProxy.from_validated(cold_proxy)
    except Exception:
        for proxy in proxies.values():
            proxy.close()
        raise

    return proxies


def register_direct_candidates(solver, proxies: dict) -> dict[str, str]:
    """Register the frozen Direct D/R candidates on a compatible solver."""
    missing = sorted(set(REQUIRED_CANDIDATES) - set(proxies))
    if missing:
        raise ValueError(f"Missing loaded Direct D/R proxies: {missing}")

    names: dict[str, str] = {}
    for key in REQUIRED_CANDIDATES:
        name = GENERATED_NAMES[key]
        if key.startswith("destroy_"):
            solver.register_development_destroy(proxies[key], name=name)
        else:
            solver.register_development_repair(proxies[key], name=name)
        names[key] = name
    return names
