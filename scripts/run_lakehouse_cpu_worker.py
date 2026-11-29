#!/usr/bin/env python3
"""
Lakehouse CPU phase worker — content_enrichment + event_deduplication (etc.) on a
non-GPU host with DB access to Widow Postgres.

No PopOS desk/GPU schedule gate. Honors ``db_pool_pressure_advisory`` like PopOS workers.

Deploy on Lakehouse (or any CPU box):
  DB_HOST=192.168.93.101 DB_PORT=6432
  OLLAMA_EMBEDDINGS_HOST=http://192.168.93.95:11434
  WORKER_PHASES=content_enrichment,event_deduplication

Widow API .env (avoid double drain):
  REMOTE_PHASE_WORKER_OWNED_PHASES=content_enrichment,event_deduplication
  # or AUTOMATION_DISABLED_SCHEDULES=content_enrichment,event_deduplication

See docs/LAKEHOUSE_CPU_WORKER.md
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
API_DIR = PROJECT_ROOT / "api"
sys.path.insert(0, str(API_DIR))
sys.path.insert(0, str(PROJECT_ROOT))

env_file = PROJECT_ROOT / ".env"
if env_file.exists():
    try:
        from dotenv import load_dotenv

        load_dotenv(env_file, override=False)
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("lakehouse_cpu_worker")

DEFAULT_SLEEP_IDLE_SEC = 30
DEFAULT_BUDGET_SEC = 900
SCHEDULER_PATH = "lakehouse_cpu"


async def _run_one_cycle(
    phases: list[str],
    budget_seconds: int,
    *,
    worker_id: str = "default",
) -> dict[str, object]:
    from services.pipeline_phase_heartbeat_service import record_phase_heartbeat
    from shared.lakehouse_cpu_worker import phase_supported_by_lakehouse_cpu_worker
    from shared.phase_drain_dispatch import drain_phase
    from shared.phase_idle_gate import drain_result_had_work

    summary: dict[str, object] = {"phases": {}}

    for phase in phases:
        if not phase_supported_by_lakehouse_cpu_worker(phase):
            logger.warning("skip unsupported phase %s", phase)
            continue

        try:
            from shared.database.pool_pressure_advisory import remote_should_defer_phase

            defer_db, adv = remote_should_defer_phase(phase)
        except Exception as exc:
            defer_db, adv = False, {"error": str(exc)[:120]}
        if defer_db:
            logger.info(
                "skip %s: db pool pressure (pressure=%s waiters=%s)",
                phase,
                adv.get("worker_pressure"),
                adv.get("worker_waiters"),
            )
            summary["phases"][phase] = {"skipped": "db_pressure", "advisory": adv}
            continue

        record_phase_heartbeat(
            phase,
            scheduler_path=SCHEDULER_PATH,
            success=True,
            items_processed=0,
            detail={"host": "lakehouse", "status": "running", "worker_id": worker_id},
        )
        try:
            result = await drain_phase(phase, budget_seconds=budget_seconds)
            summary["phases"][phase] = result
            logger.info("phase %s result=%s", phase, result)
            items = 0
            if isinstance(result, dict):
                for key in ("processed", "merged", "checked", "articles_enriched"):
                    if isinstance(result.get(key), int):
                        items = max(items, int(result[key]))
            record_phase_heartbeat(
                phase,
                scheduler_path=SCHEDULER_PATH,
                success=not (isinstance(result, dict) and result.get("error")),
                items_processed=items,
                detail={
                    "host": "lakehouse",
                    "status": "complete",
                    "worker_id": worker_id,
                    "had_work": drain_result_had_work(result),
                },
            )
        except Exception as exc:
            logger.exception("phase %s failed: %s", phase, exc)
            summary["phases"][phase] = {"error": str(exc)[:300]}
            record_phase_heartbeat(
                phase,
                scheduler_path=SCHEDULER_PATH,
                success=False,
                items_processed=0,
                detail={"host": "lakehouse", "status": "failed", "error": str(exc)[:200]},
            )

    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Lakehouse CPU phase worker")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--budget-seconds", type=int, default=DEFAULT_BUDGET_SEC)
    parser.add_argument("--idle-sleep", type=int, default=DEFAULT_SLEEP_IDLE_SEC)
    parser.add_argument("--phases", default="", help="Overrides WORKER_PHASES")
    parser.add_argument("--worker-id", default="cpu")
    args = parser.parse_args()

    from shared.lakehouse_cpu_worker import (
        ensure_lakehouse_worker_env,
        is_lakehouse_cpu_worker_process,
        lakehouse_worker_phases,
        phase_supported_by_lakehouse_cpu_worker,
    )

    ensure_lakehouse_worker_env()
    if args.phases.strip():
        os.environ["WORKER_PHASES"] = args.phases.strip()

    if not is_lakehouse_cpu_worker_process():
        logger.error("WORKER_EXECUTION_HOST must be lakehouse (or LAKEHOUSE_CPU_WORKER=true)")
        return 2

    if args.phases.strip():
        phases = [x.strip() for x in args.phases.split(",") if x.strip()]
    else:
        phases = sorted(lakehouse_worker_phases())
    phases = [p for p in phases if phase_supported_by_lakehouse_cpu_worker(p)]
    if not phases:
        logger.error("no supported phases in WORKER_PHASES")
        return 2

    worker_id = (args.worker_id or "cpu").strip()
    logger.info(
        "Lakehouse CPU worker id=%s phases=%s DB=%s:%s embeddings=%s",
        worker_id,
        phases,
        os.getenv("DB_HOST"),
        os.getenv("DB_PORT"),
        os.getenv("OLLAMA_EMBEDDINGS_HOST"),
    )

    while True:
        summary = asyncio.run(
            _run_one_cycle(phases, args.budget_seconds, worker_id=worker_id)
        )
        logger.info("cycle summary=%s", summary)
        if args.once:
            return 0
        time.sleep(max(5, int(args.idle_sleep)))


if __name__ == "__main__":
    raise SystemExit(main())