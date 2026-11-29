#!/usr/bin/env python3
"""
Widow (or any DB-local host): run DB-adjacent automation steps without FastAPI or AutomationManager.

Use when the main GPU machine runs the API + AutomationManager but RSS and light SQL-heavy sync run next to Postgres.

Typical cron (every 15 min for sync; RSS often stays on newsplatform-secondary.service instead):
  cd /opt/news-intelligence && PYTHONPATH=/opt/news-intelligence:/opt/news-intelligence/api \\
    .venv/bin/python api/scripts/run_widow_db_adjacent.py --context-sync --entity-profile-sync --pending-db-flush

See docs/WIDOW_DB_ADJACENT_CRON.md
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_DIR = _REPO_ROOT / "api"
for p in (_REPO_ROOT, _API_DIR):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    for env_file in (
        _REPO_ROOT / ".env",
        _REPO_ROOT / "configs" / ".env",
    ):
        if env_file.is_file():
            load_dotenv(env_file, override=False)


def _run_rss() -> int:
    from api.collectors.rss_collector import collect_rss_feeds
    from api.shared.domain_registry import url_schema_pairs

    pairs = url_schema_pairs()
    logging.info(
        "RSS domain registry (deploy same api/config/domains/*.yaml as main): %s",
        ", ".join(f"{k}→{s}" for k, s in pairs),
    )

    n = collect_rss_feeds()
    # Result is now a dict with 'activity', 'errors', etc. — extract count for logging
    activity = n.get("activity", 0) if isinstance(n, dict) else int(n) if not isinstance(n, str) else 0
    logging.info("RSS: %s articles touched (new+updated)", activity)
    return activity


def _run_context_sync() -> None:
    from services.context_processor_service import sync_domain_articles_to_contexts
    from api.shared.domain_registry import get_active_domain_keys

    for domain_key in get_active_domain_keys():
        try:
            total = sync_domain_articles_to_contexts(domain_key, limit=100)
            if total > 0:
                logging.info("context_sync %s: %s contexts", domain_key, total)
        except Exception as e:
            logging.warning("context_sync %s failed: %s", domain_key, e)


def _run_entity_profile_sync() -> None:
    from services.entity_profile_sync_service import sync_domain_entity_profiles
    from api.shared.domain_registry import get_active_domain_keys

    for domain_key in get_active_domain_keys():
        try:
            total = sync_domain_entity_profiles(domain_key)
            if total > 0:
                logging.info("entity_profile_sync %s: %s mappings", domain_key, total)
        except Exception as e:
            logging.warning("entity_profile_sync %s failed: %s", domain_key, e)


def _run_pending_db_flush() -> None:
    from api.shared.database.pending_db_writes import flush_pending_writes

    stats = flush_pending_writes()
    logging.info("pending_db_flush: %s", stats)


def _run_terminate_idle_in_transaction(minutes: int = 5) -> int:
    """Terminate stale idle-in-transaction sessions (pool leak recovery)."""
    from api.shared.database import ephemeral_db_connection_context

    terminated = 0
    with ephemeral_db_connection_context() as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND state = 'idle in transaction'
                  AND pid <> pg_backend_pid()
                  AND state_change < NOW() - (%s || ' minutes')::interval
                """,
                (str(max(1, minutes)),),
            )
            terminated = cur.rowcount
    logging.info(
        "idle_in_tx_cleanup: terminated %s session(s) older than %s min",
        terminated,
        minutes,
    )
    return terminated


def main() -> int:
    parser = argparse.ArgumentParser(description="Widow DB-adjacent batch (no API)")
    parser.add_argument("--rss", action="store_true", help="Run collect_rss_feeds (omit if newsplatform-secondary runs RSS)")
    parser.add_argument("--context-sync", action="store_true")
    parser.add_argument("--entity-profile-sync", action="store_true")
    parser.add_argument("--pending-db-flush", action="store_true")
    parser.add_argument(
        "--terminate-idle-in-tx",
        action="store_true",
        help="Terminate idle-in-transaction sessions older than --idle-in-tx-minutes",
    )
    parser.add_argument(
        "--idle-in-tx-minutes",
        type=int,
        default=5,
        help="Age threshold for --terminate-idle-in-tx (default 5)",
    )
    args = parser.parse_args()

    if not any(
        (
            args.rss,
            args.context_sync,
            args.entity_profile_sync,
            args.pending_db_flush,
            args.terminate_idle_in_tx,
        )
    ):
        parser.print_help()
        return 2

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    _load_env()

    from services.pipeline_schedule_service import db_adjacent_sync_allowed, rss_collection_allowed

    if args.rss:
        if rss_collection_allowed() or os.environ.get("FORCE_RSS"):
            _run_rss()
        else:
            logging.info("RSS skipped (pipeline quiet window)")
    if args.context_sync:
        if db_adjacent_sync_allowed() or os.environ.get("FORCE_DB_SYNC"):
            _run_context_sync()
        else:
            logging.info("context_sync skipped (pipeline quiet window)")
    if args.entity_profile_sync:
        if db_adjacent_sync_allowed() or os.environ.get("FORCE_DB_SYNC"):
            _run_entity_profile_sync()
        else:
            logging.info("entity_profile_sync skipped (pipeline quiet window)")
    if args.pending_db_flush:
        _run_pending_db_flush()
    if args.terminate_idle_in_tx:
        _run_terminate_idle_in_transaction(minutes=args.idle_in_tx_minutes)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
