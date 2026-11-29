"""
CPU offload helper (legacy module name). NAS at 192.168.93.100 is storage-only.

Prefer ``run_popos_phase_worker.py`` on PopOS for enrich/dedupe. See ``docs/LAKEHOUSE_CPU_WORKER.md``.
"""

from __future__ import annotations

import os

from api.config.runtime import env_int, env_str
# Default catch-up pair: spine fetch + dedupe debt (embeddings only).
LAKEHOUSE_CPU_DEFAULT_PHASES: tuple[str, ...] = (
    "content_enrichment",
    "event_deduplication",
)

LAKEHOUSE_CPU_SUPPORTED_PHASES: frozenset[str] = frozenset(
    {
        "content_enrichment",
        "event_deduplication",
        "spine_sql_tail",
    }
)


def is_lakehouse_cpu_worker_process() -> bool:
    host = env_str("WORKER_EXECUTION_HOST", "").strip().lower()
    if host == "lakehouse":
        return True
    return env_str("LAKEHOUSE_CPU_WORKER", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def lakehouse_worker_phases() -> frozenset[str]:
    raw = env_str("WORKER_PHASES", "").strip()
    if raw:
        return frozenset(x.strip() for x in raw.split(",") if x.strip())
    return frozenset(LAKEHOUSE_CPU_DEFAULT_PHASES)


def phase_supported_by_lakehouse_cpu_worker(phase: str) -> bool:
    name = (phase or "").strip()
    return bool(name) and name in LAKEHOUSE_CPU_SUPPORTED_PHASES


def ensure_lakehouse_worker_env() -> None:
    """Idempotent env for CPU-only remote worker (call from ``run_lakehouse_cpu_worker``)."""
    os.environ.setdefault("WORKER_EXECUTION_HOST", "lakehouse")
    os.environ.setdefault("LAKEHOUSE_CPU_WORKER", "true")
    if not (os.environ.get("WORKER_PHASES") or "").strip():
        os.environ["WORKER_PHASES"] = ",".join(LAKEHOUSE_CPU_DEFAULT_PHASES)

    os.environ["OLLAMA_DUAL_HOST_ROUTING_ENABLED"] = "false"
    os.environ.setdefault("AUTOMATION_DUAL_LANE", "false")
    os.environ.setdefault("POPOS_DB_PRESSURE_DEFER_ENABLED", "true")

    # Small pool — Lakehouse must not starve Widow API workers.
    os.environ.setdefault("DB_POOL_WORKER_MAX", "8")
    os.environ.setdefault("DB_POOL_WORKER_MIN", "1")

    # Embeddings for event_dedup; no local generate GPU.
    os.environ.setdefault(
        "OLLAMA_EMBEDDINGS_HOST",
        env_str("LAKEHOUSE_OLLAMA_EMBEDDINGS_HOST", "http://192.168.93.95:11434"),
    )
    os.environ.setdefault("MAX_CONCURRENT_OLLAMA_TASKS", "2")
    os.environ.setdefault("OLLAMA_CONCURRENCY", "2")

    os.environ.setdefault("DB_HOST", "192.168.93.101")
    os.environ.setdefault("DB_PORT", "6432")


def event_deduplication_drain_limit() -> int:
    return max(10, env_int("EVENT_DEDUPLICATION_BATCH_LIMIT", 200))