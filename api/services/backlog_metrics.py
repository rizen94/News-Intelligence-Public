"""
Backlog metrics — pending work counts per automation phase for orchestrator priority.
Counts are defined to match each phase’s real eligibility (what automation would select),
not coarse table totals, so Monitor ``pending_records`` reflects actionable backlog.

**topic_clustering (default):** ``pending`` = articles with no ``metadata.pipeline.topic_clustering.last_pass_at``
that have sufficient body text — i.e. never completed a successful clustering pass (including
``no_topics_extracted`` outcomes). Legacy “churn” counting (low average confidence after assignments)
is available via ``TOPIC_CLUSTERING_BACKLOG_USE_PASS_MARKER=false``.

**Other phases:** ``PIPELINE_BACKLOG_USE_PASS_MARKERS`` (default true) and per-phase
``<PHASE>_BACKLOG_USE_PASS_MARKER`` gate the same ``metadata.pipeline.<phase>.last_pass_at`` pattern for
entity_extraction, metadata_enrichment, storyline_discovery, event_extraction, sentiment_analysis,
claim_extraction, and event_tracking. ``entity_profile_sync`` uses ``old_entity_to_new`` as the completion
signal (no separate pass field).

Used by the automation manager to: skip empty cycles, run backlog mode (shorter interval),
and queue tasks by amount of work (most first). When workload-driven scheduling is on,
phases listed here are eligible every tick (subject to cooldown) when they have work;
phases not listed still use interval-based scheduling. Adding more phases to
_get_raw_pending_counts and BATCH_SIZE_PER_TASK makes more of the pipeline workload-driven.
"""

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from api.shared.article_processing_gates import (
    sql_context_sync_article_ready,
    sql_ml_ready_and_content_bounds,
)
from api.shared.domain_registry import get_pipeline_schema_names_active, pipeline_url_schema_pairs
from api.shared.pipeline_pass_marker import (
    phase_backlog_uses_pass_marker,
    sql_article_pass_null,
    sql_context_pass_null,
)
from api.shared.pipeline_article_selection import sql_order_created_at
from api.shared import batch_limits

logger = logging.getLogger(__name__)

def _backlog_cache_ttl_seconds() -> int:
    """Cache TTL for pending/backlog counts; override via BACKLOG_CACHE_TTL_SECONDS."""
    raw = os.getenv("BACKLOG_CACHE_TTL_SECONDS", "120").strip()
    try:
        return max(15, int(raw))
    except ValueError:
        return 90


# Cache TTL seconds; scheduler runs every 5s, default refresh every 90s
BACKLOG_CACHE_TTL = _backlog_cache_ttl_seconds()
_backlog_cache: dict[str, int] = {}
_backlog_cache_time: float = 0

# nightly_enrichment_context is in SKIP_WHEN_EMPTY but not RAW_PENDING_COUNT_KEYS
# because it's interval-based, not pending-driven (see original set)
RAW_PENDING_COUNT_KEYS = frozenset({
    *batch_limits.RAW_PENDING_COUNT_KEYS,
    "nightly_enrichment_context",
})


def _default_batch_for_unknown_phase() -> int:
    """When a phase has pending counts but no BATCH_SIZE_PER_TASK entry, subtract at least this many rows per run so row-excess backlog != pending (scheduler); Monitor shows ceil(pending/batch) as batches_to_drain."""
    try:
        v = int(os.environ.get("BACKLOG_METRICS_DEFAULT_BATCH_SIZE", "1"))
    except (TypeError, ValueError):
        v = 1
    return max(1, min(v, 50_000))


# Keys assigned in _get_raw_pending_counts (keep in sync with that function).
# Invariant: SKIP_WHEN_EMPTY must be a subset — otherwise AutomationManager never schedules those phases
# (pending defaults to 0). Validated at import below after SKIP_WHEN_EMPTY is defined.
RAW_PENDING_COUNT_KEYS = frozenset(
    {
        "content_enrichment",
        "context_sync",
        "event_tracking",
        "claim_extraction",
        "entity_profile_build",
        "investigation_report_refresh",
        "document_processing",
        "pending_db_flush",
        "content_refinement_queue",
        "metadata_enrichment",
        "ml_processing",
        "entity_extraction",
        # Archived: output via unified_intake_extraction — backlog will stay 0
        "sentiment_analysis",  # noqa: ERA001 — archived phase, kept for backward-compat
        "quality_scoring",     # noqa: ERA001 — archived phase, kept for backward-compat
        "storyline_processing",
        "topic_clustering",
        "timeline_generation",
        "storyline_discovery",
        "proactive_detection",
        "storyline_assembly",
        "rag_enhancement",
        "event_extraction",
        "storyline_automation",
        "claims_to_facts",
        "legislative_references",
        "entity_profile_sync",
        "entity_enrichment",
        "entity_dossier_compile",
        "story_enhancement",
        "storyline_synthesis",
        "graph_connection_distillation",
        "nightly_enrichment_context",
        # Interval-noise phases now pending-driven (ops capacity cascade)
        "extracted_claims_dedupe",
        "event_deduplication",
        "story_continuation",
        "event_coherence_review",
        # Scientific paper pathway (LLM axes + literature appraisal)
        "research_paper_profiling",
        "claim_evidence_appraisal",
        "cross_domain_synthesis",
        "claim_subject_gap_refresh",
        "pattern_recognition",
    }
)


def _get_raw_pending_counts(*, budget_s: Optional[float] = None) -> dict[str, int]:
    """Query all raw pending-work counts (not cached — called by the cached wrapper).

    ``budget_s``: when set (e.g. Prometheus scrape path), stop issuing new COUNT queries
    after the wall-clock budget and fill remaining keys with 0 so callers return promptly.
    """
    raw: dict[str, int] = {}
    deadline = (time.monotonic() + float(budget_s)) if budget_s is not None else None
    skipped = 0

    def _over_budget() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    def _put(key: str, fn) -> None:
        nonlocal skipped
        if _over_budget():
            raw[key] = 0
            skipped += 1
            return
        try:
            raw[key] = int(fn() or 0)
        except Exception as e:
            logger.debug("backlog_metrics count %s failed: %s", key, e)
            raw[key] = 0

    try:
        _put("content_enrichment", _count_content_enrichment_backlog)
        _put("context_sync", _count_context_sync_backlog)
        _put("event_tracking", _count_event_tracking_backlog)
        _put("claim_extraction", _count_claim_extraction_backlog)
        _put("entity_profile_build", _count_entity_profile_build_backlog)
        _put("investigation_report_refresh", _count_investigation_report_backlog)
        _put("document_processing", _count_document_processing_backlog)
        if _over_budget():
            raw["pending_db_flush"] = 0
            skipped += 1
        else:
            try:
                from api.shared.database.pending_db_writes import pending_line_count

                raw["pending_db_flush"] = int(pending_line_count() or 0)
            except Exception:
                raw["pending_db_flush"] = 0
        _put("content_refinement_queue", _count_content_refinement_queue_pending)
        _put("metadata_enrichment", _count_metadata_enrichment_pending)
        _put("ml_processing", _count_ml_processing_pending)
        _put("entity_extraction", _count_entity_extraction_pending)
        _put("sentiment_analysis", _count_sentiment_analysis_pending)
        _put("quality_scoring", _count_quality_scoring_pending)
        _put("storyline_processing", _count_storyline_processing_pending)
        _put("topic_clustering", _count_topic_clustering_pending)
        _put("timeline_generation", _count_timeline_generation_pending)
        _put("storyline_discovery", _count_storyline_discovery_pending)
        _put("rag_enhancement", _count_rag_enhancement_pending)
        _put("event_extraction", _count_event_extraction_pending)
        _put("proactive_detection", _count_proactive_detection_pending)
        _put("storyline_assembly", _count_storyline_assembly_pending)
        _put("storyline_automation", _count_storyline_automation_pending)
        _put("claims_to_facts", _count_claims_to_facts_pending)
        _put("legislative_references", _count_legislative_references_backlog)
        _put("entity_profile_sync", _count_entity_profile_sync_pending)
        _put("entity_enrichment", _count_entity_enrichment_pending)
        _put("entity_dossier_compile", _count_entity_dossier_compile_pending)
        _put("story_enhancement", _count_story_enhancement_pending)
        _put("storyline_synthesis", _count_storyline_synthesis_pending)
        _put("graph_connection_distillation", _count_graph_connection_distillation_pending)
        raw["nightly_enrichment_context"] = (
            int(raw.get("content_enrichment", 0) or 0)
            + int(raw.get("context_sync", 0) or 0)
            + int(raw.get("content_refinement_queue", 0) or 0)
        )
        _put("extracted_claims_dedupe", _count_extracted_claims_dedupe_pending)
        _put("event_deduplication", _count_event_deduplication_pending)
        _put("story_continuation", _count_story_continuation_pending)
        _put("event_coherence_review", _count_event_coherence_review_pending)
        _put("research_paper_profiling", _count_research_paper_profiling_pending)
        _put("claim_evidence_appraisal", _count_claim_evidence_appraisal_pending)
        _put("cross_domain_synthesis", _count_cross_domain_synthesis_pending)
        _put("claim_subject_gap_refresh", _count_claim_subject_gap_refresh_pending)
        _put("pattern_recognition", _count_pattern_recognition_pending)
        if skipped:
            logger.warning(
                "backlog_metrics _get_raw_pending_counts: budget %.1fs exhausted; skipped %s phase counts",
                float(budget_s or 0),
                skipped,
            )
    except Exception as e:
        logger.warning("backlog_metrics _get_raw_pending_counts: %s", e)
        for k in RAW_PENDING_COUNT_KEYS:
            raw.setdefault(k, 0)
        return raw
    built = frozenset(raw.keys())
    if built != RAW_PENDING_COUNT_KEYS:
        raise RuntimeError(
            "backlog_metrics: _get_raw_pending_counts keys drifted from RAW_PENDING_COUNT_KEYS — "
            f"extra={sorted(built - RAW_PENDING_COUNT_KEYS)} "
            f"missing={sorted(RAW_PENDING_COUNT_KEYS - built)}"
        )
    return raw


# Two cached dicts: raw pending (for SKIP_WHEN_EMPTY) and true backlog (for priority/interval)
_pending_cache: dict[str, int] = {}
_pending_cache_time: float = 0
_pending_cache_wall_utc: str | None = None


def invalidate_backlog_metrics_cache() -> None:
    """Force the next get_all_pending_counts / get_all_backlog_counts to re-query the DB."""
    global _backlog_cache_time
    _backlog_cache_time = 0.0


def _per_run_batch_size(task: str) -> int:
    """Align backlog subtraction with actual automation batch sizes (env-tunable for claim phases)."""
    if task in batch_limits.NO_BACKLOG_BATCH_SUBTRACT_PHASES:
        return 0
    if task == "entity_extraction":
        try:
            n = int(os.environ.get("ENTITY_EXTRACTION_ARTICLES_PER_DOMAIN", "20"))
            n = max(5, min(120, n))
            doms = len(get_pipeline_schema_names_active()) or 1
            return n * doms
        except Exception:
            pass
    if task == "claim_extraction":
        try:
            from services.claim_extraction_service import get_claim_extraction_batch_limit

            return int(get_claim_extraction_batch_limit())
        except Exception:
            pass
    if task == "claims_to_facts":
        try:
            from services.claim_extraction_service import get_claims_to_facts_batch_limit

            return int(get_claims_to_facts_batch_limit())
        except Exception:
            pass
    if task == "topic_clustering":
        try:
            doms = len(get_pipeline_schema_names_active()) or 1
            return 20 * doms
        except Exception:
            pass
    if task == "storyline_automation":
        try:
            from api.shared.domain_registry import get_pipeline_active_domain_keys

            doms = len(get_pipeline_active_domain_keys()) or 1
            return 5 * doms
        except Exception:
            pass
    if task == "story_enhancement":
        try:
            from api.shared.pipeline_resource_policy import story_enhancement_run_limits

            limits = story_enhancement_run_limits()
            return (
                int(limits["fact_batch"])
                + int(limits["queue_batch"])
                + int(limits["enrich_limit"])
                + int(limits["build_limit"])
            )
        except Exception:
            return int(batch_limits.BATCH_SIZE_PER_TASK["story_enhancement"])
    if task in batch_limits.BATCH_SIZE_PER_TASK:
        return int(batch_limits.BATCH_SIZE_PER_TASK[task])
    return _default_batch_for_unknown_phase()


def get_per_run_batch_size_for_phase(phase_name: str) -> int:
    """Rows/items assumed processed in one automation run of ``phase_name`` (for Monitor / processing_progress)."""
    return _per_run_batch_size(phase_name)


def peek_pending_counts_cache() -> tuple[dict[str, int], dict[str, int], str | None]:
    """In-process pending/backlog caches only — no DB refresh (Monitor under pool pressure)."""
    return _pending_cache.copy(), _backlog_cache.copy(), _pending_cache_wall_utc


def get_pending_counts_cache_meta() -> dict[str, Any]:
    """Wall time and age of the last pending COUNT sweep (single snapshot for Monitor Pulse)."""
    age: float | None = None
    if _pending_cache_time > 0:
        age = round(time.monotonic() - _pending_cache_time, 1)
    return {
        "as_of_utc": _pending_cache_wall_utc,
        "age_seconds": age,
        "phase_count": len(_pending_cache),
    }


def _refresh_cache(*, budget_s: Optional[float] = None) -> None:
    """Refresh both pending and backlog caches (single-flight — one COUNT sweep at a time)."""
    global _backlog_cache, _backlog_cache_time, _pending_cache, _pending_cache_time
    global _pending_cache_wall_utc
    now = time.monotonic()
    if now - _backlog_cache_time <= BACKLOG_CACHE_TTL and _backlog_cache:
        return

    with _CACHE_REFRESH_LOCK:
        now = time.monotonic()
        if now - _backlog_cache_time <= BACKLOG_CACHE_TTL and _backlog_cache:
            return

        raw = _get_raw_pending_counts(budget_s=budget_s)
        _pending_cache = raw.copy()
        _pending_cache_time = now
        _pending_cache_wall_utc = datetime.now(timezone.utc).isoformat()

        out: dict[str, int] = {}
        for task, pending in raw.items():
            batch = _per_run_batch_size(task)
            out[task] = max(pending - batch, 0)
        _backlog_cache = out
        _backlog_cache_time = now


def get_scheduler_pending_counts(*, refresh_budget_s: float = 12.0) -> dict[str, int]:
    """Automation scheduler tick: prefer cache, cap refresh wall time, no parallel COUNT storms."""
    return get_all_pending_counts(
        prefer_stale=True,
        max_stale_s=float(BACKLOG_CACHE_TTL),
        refresh_budget_s=refresh_budget_s,
    )


def get_scheduler_backlog_counts(*, refresh_budget_s: float = 12.0) -> dict[str, int]:
    return get_all_backlog_counts(
        prefer_stale=True,
        max_stale_s=float(BACKLOG_CACHE_TTL),
        refresh_budget_s=refresh_budget_s,
    )


def get_all_backlog_counts(
    *,
    prefer_stale: bool = False,
    max_stale_s: float = 600.0,
    refresh_budget_s: Optional[float] = None,
    skip_refresh_if_empty: bool = False,
) -> dict[str, int]:
    """
    Return current **backlog** count per phase — pending work *exceeding* one batch.
    Cached for BACKLOG_CACHE_TTL.  Values > 0 mean genuine backlog (more work than
    one run can handle); 0 means the task is keeping up or idle.
    Used for priority boosting and interval shortening.

    ``prefer_stale``: for scrape/Monitor paths — return cache up to ``max_stale_s`` without
    blocking on a full COUNT refresh. When cache is empty/too old, refresh with optional
    ``refresh_budget_s`` wall-clock cap.
    ``skip_refresh_if_empty``: with prefer_stale, return {} instead of blocking when cold.
    """
    now = time.monotonic()
    if prefer_stale and _backlog_cache and (now - _backlog_cache_time) <= float(max_stale_s):
        return _backlog_cache.copy()
    if prefer_stale and skip_refresh_if_empty and not _backlog_cache:
        return {}
    _refresh_cache(budget_s=refresh_budget_s)
    return _backlog_cache.copy()


def get_all_pending_counts(
    *,
    prefer_stale: bool = False,
    max_stale_s: float = 600.0,
    refresh_budget_s: Optional[float] = None,
    skip_refresh_if_empty: bool = False,
) -> dict[str, int]:
    """
    Return raw pending-work counts per phase (items waiting, regardless of batch size).
    Used by SKIP_WHEN_EMPTY — a task with *any* pending work (even 1 item) should still run.

    See ``get_all_backlog_counts`` for ``prefer_stale`` / ``refresh_budget_s`` (Prometheus).
    """
    now = time.monotonic()
    if prefer_stale and _pending_cache and (now - _pending_cache_time) <= float(max_stale_s):
        return _pending_cache.copy()
    if prefer_stale and skip_refresh_if_empty and not _pending_cache:
        return {}
    _refresh_cache(budget_s=refresh_budget_s)
    return _pending_cache.copy()


def kick_backlog_cache_refresh(*, budget_s: Optional[float] = 45.0) -> None:
    """Daemon refresh so Prometheus can prefer_stale without blocking scrapes."""
    global _BACKLOG_BG_REFRESHING
    with _BACKLOG_BG_LOCK:
        if _BACKLOG_BG_REFRESHING:
            return
        _BACKLOG_BG_REFRESHING = True

    def _run() -> None:
        global _BACKLOG_BG_REFRESHING
        try:
            # Force re-query even if TTL says fresh (cold path uses empty cache).
            global _backlog_cache_time
            _backlog_cache_time = 0.0
            _refresh_cache(budget_s=budget_s)
        except Exception as e:
            logger.warning("backlog_metrics background refresh failed: %s", e)
        finally:
            with _BACKLOG_BG_LOCK:
                _BACKLOG_BG_REFRESHING = False

    threading.Thread(target=_run, name="ni-backlog-refresh", daemon=True).start()


_BACKLOG_BG_LOCK = threading.Lock()
_BACKLOG_BG_REFRESHING = False
_CACHE_REFRESH_LOCK = threading.Lock()


def get_backlog_count(task_name: str) -> Optional[int]:
    """Return backlog for one task; uses cache. Returns None if task has no backlog metric."""
    counts = get_all_backlog_counts()
    if task_name in counts:
        return counts[task_name]
    return None


def _backlog_metrics_prefer_ui_pool() -> bool:
    return os.environ.get("BACKLOG_METRICS_USE_UI_POOL", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _get_conn():
    """
    Read-only COUNT queries for backlog / Monitor.

    Default **monitor pool** so pending refresh does not compete with reader UI or automation.
    Set ``BACKLOG_METRICS_USE_MONITOR_POOL=false`` to fall back to UI/worker pools.
    """
    if os.getenv("BACKLOG_METRICS_USE_MONITOR_POOL", "true").lower() not in (
        "0",
        "false",
        "no",
        "off",
    ):
        try:
            from api.shared.database import get_monitoring_db_connection

            return get_monitoring_db_connection()
        except Exception:
            pass
    if _backlog_metrics_prefer_ui_pool():
        try:
            from api.shared.database import get_ui_db_connection

            return get_ui_db_connection()
        except Exception:
            pass
    try:
        from api.shared.database import get_db_connection

        return get_db_connection()
    except Exception:
        try:
            from api.shared.database import get_ui_db_connection

            conn = get_ui_db_connection()
            logger.debug("backlog_metrics: worker pool failed; using UI pool for pending counts")
            return conn
        except Exception:
            return None


def _event_tracking_scan_window_params() -> tuple[int, int]:
    """Max age (days) and min content length — must match ``discover_events_from_contexts``."""
    try:
        from api.config.settings import event_tracking_max_age_days, event_tracking_min_content_len

        return int(event_tracking_max_age_days()), int(event_tracking_min_content_len())
    except Exception:
        d = int(os.environ.get("EVENT_TRACKING_MAX_AGE_DAYS", "14") or 14)
        n = int(os.environ.get("EVENT_TRACKING_MIN_CONTENT_LEN", "180") or 180)
        return max(1, min(d, 365)), max(1, min(n, 50_000))


def _claim_extraction_min_text_length() -> int:
    """Matches ``extract_claims_for_context`` (title+body strip length gate)."""
    try:
        n = int(os.environ.get("CLAIM_EXTRACTION_MIN_TEXT_LEN", "80"))
    except (TypeError, ValueError):
        n = 80
    return max(40, min(n, 2000))


def _count_content_enrichment_backlog() -> int:
    """Articles (across active domain schemas) pending full-text enrichment.
    Matches content_enrichment batch query: enrichment_status NULL/pending/failed, attempts < 3, has URL."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.articles
                    WHERE (enrichment_status IS NULL OR enrichment_status IN ('pending', 'failed', 'pull_deferred'))
                      AND COALESCE(enrichment_attempts, 0) < 3
                      AND url IS NOT NULL AND url != ''
                    """
                )
                total += cur.fetchone()[0] or 0
        return total
    except Exception as e:
        logger.debug("backlog content_enrichment count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_context_sync_backlog() -> int:
    """Articles not yet in article_to_context — matches ``sync_domain_articles_to_contexts`` (excludes removed).
    Includes pass marker guard to avoid counting articles that already completed context_sync phase."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    ready = sql_context_sync_article_ready("a")
    pass_sql = ""
    if phase_backlog_uses_pass_marker("context_sync"):
        pass_sql = f" AND ({sql_article_pass_null('context_sync', 'a')}) "
    try:
        for domain_key, schema in pipeline_url_schema_pairs():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.articles a
                    LEFT JOIN intelligence.article_to_context atc
                      ON atc.domain_key = %s AND atc.article_id = a.id
                    WHERE atc.context_id IS NULL
                      AND (a.enrichment_status IS NULL OR a.enrichment_status != 'removed')
                      AND ({ready})
                      {pass_sql}
                    """,
                    (domain_key,),
                )
                total += cur.fetchone()[0] or 0
        return total
    except Exception as e:
        logger.debug("backlog context_sync count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_event_tracking_backlog() -> int:
    """Contexts the ``event_tracking`` phase can select: same window, min length, and
    ``NOT EXISTS`` chronicle link predicate as ``discover_events_from_contexts`` (not
    ``COUNT(contexts) - COUNT(event_chronicles)``, which is not meaningful work remaining)."""
    max_age_days, min_len = _event_tracking_scan_window_params()
    conn = _get_conn()
    if not conn:
        return 0
    pass_sql = ""
    if phase_backlog_uses_pass_marker("event_tracking"):
        pass_sql = f" AND ({sql_context_pass_null('event_tracking', 'c')}) "
    try:
        with conn.cursor() as cur:
            # Cap hard: jsonb chronicle scan is expensive under load; scrape/Monitor
            # must not wait 30s+ per phase (was blowing Homelab scrape_timeout).
            cur.execute("SET LOCAL statement_timeout = '8s'")
            cur.execute(
                f"""
                SELECT COUNT(*) FROM intelligence.contexts c
                WHERE c.created_at >= NOW() - (%s * INTERVAL '1 day')
                  AND LENGTH(COALESCE(c.content, '')) >= %s
                  AND NOT EXISTS (
                      SELECT 1 FROM intelligence.event_chronicles ec,
                      LATERAL jsonb_array_elements(ec.developments) AS dev
                      WHERE (dev->>'context_id')::int = c.id
                  )
                  {pass_sql}
                """,
                (max_age_days, min_len),
            )
            return int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.warning("backlog event_tracking count failed (showing 0): %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_claim_extraction_backlog() -> int:
    """Contexts claim_extraction would select — same gate as ``sql_claim_extraction_eligible``
    (min text + pass-null + fusion gap-fill when intake fusion is on)."""
    conn = _get_conn()
    if not conn:
        return 0
    try:
        from services.claim_extraction_service import sql_claim_extraction_eligible

        eligible = sql_claim_extraction_eligible("c")
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '8s'")
            cur.execute(
                f"""
                SELECT COUNT(*) FROM intelligence.contexts c
                WHERE {eligible}
                """
            )
            return int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.debug("backlog claim_extraction count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_entity_profile_build_backlog() -> int:
    """Profiles selectable for build — same filters as ``get_entity_profile_ids_to_build``."""
    try:
        from services.entity_profile_builder_service import count_entity_profile_ids_to_build

        return count_entity_profile_ids_to_build()
    except Exception as e:
        logger.debug("backlog entity_profile_build count: %s", e)
        return 0


def _count_investigation_report_backlog() -> int:
    """Tracked events without an event_report (new reports needed)."""
    conn = _get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            cur.execute(
                """
                SELECT COUNT(*) FROM intelligence.tracked_events te
                WHERE NOT EXISTS (
                    SELECT 1 FROM intelligence.event_reports er WHERE er.event_id = te.id
                )
                """
            )
            return cur.fetchone()[0] or 0
    except Exception as e:
        logger.debug("backlog investigation_report count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_content_refinement_queue_pending() -> int:
    """Pending refinement jobs — same predicate as queue claim (status='pending')."""
    from api.shared.content_refinement_queue_eligibility import (
        sql_content_refinement_queue_pending,
    )

    conn = _get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT COUNT(*) FROM intelligence.content_refinement_queue q
                WHERE {sql_content_refinement_queue_pending("q")}
                """
            )
            return int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.debug("backlog content_refinement_queue count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_document_processing_backlog() -> int:
    """Documents with source_url but not yet extracted (PDF download + section/entity extraction)."""
    conn = _get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            cur.execute(
                """
                SELECT COUNT(*) FROM intelligence.processed_documents
                WHERE source_url IS NOT NULL AND source_url != ''
                  AND (extracted_sections IS NULL OR extracted_sections = '[]'::jsonb)
                  AND (metadata IS NULL OR (metadata->'processing'->>'permanent_failure') IS DISTINCT FROM 'true')
                """
            )
            return cur.fetchone()[0] or 0
    except Exception as e:
        logger.debug("backlog document_processing count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_metadata_enrichment_pending() -> int:
    """Articles pending metadata batch (matches run_metadata_enrichment_batch_for_domains)."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    pass_sql = ""
    if phase_backlog_uses_pass_marker("metadata_enrichment"):
        pass_sql = f" AND ({sql_article_pass_null('metadata_enrichment', 'a')}) "
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.articles a
                    WHERE a.content IS NOT NULL AND LENGTH(a.content) > 50
                      AND (a.metadata IS NULL OR (a.metadata->>'enrichment_done') IS NULL)
                      {pass_sql}
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog metadata_enrichment count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_ml_processing_pending() -> int:
    """Articles not yet through ML background queue (ml_processed).
    Includes pass marker guard to exclude articles that completed ml_preprocessing phase."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    ml_ready = sql_ml_ready_and_content_bounds()
    pass_sql = ""
    if phase_backlog_uses_pass_marker("ml_preprocessing"):
        pass_sql = f" AND ({sql_article_pass_null('ml_preprocessing', 'a')}) "
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.articles a
                    WHERE a.ml_processed = FALSE
                      AND ({ml_ready})
                      {pass_sql}
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog ml_processing count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_entity_extraction_pending() -> int:
    """Articles eligible for entity extraction (matches automation_manager join filter)."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    pass_sql = ""
    if phase_backlog_uses_pass_marker("entity_extraction"):
        pass_sql = f" AND ({sql_article_pass_null('entity_extraction', 'a')}) "
    try:
        from api.shared.article_signal_gate import sql_article_signal_full_lane_and
        from api.shared.article_processing_gates import sql_exclude_short_rss_complete

        short_complete = sql_exclude_short_rss_complete("a")
        for schema in get_pipeline_schema_names_active():
            sig = sql_article_signal_full_lane_and("a", schema)
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.articles a
                    LEFT JOIN {schema}.article_entities ae ON ae.article_id = a.id
                    WHERE ae.id IS NULL
                      AND COALESCE((a.metadata #>> '{{pipeline_skip,entity_extraction_skip}}')::boolean, false) = false
                      AND a.content IS NOT NULL
                      AND LENGTH(a.content) > 100
                      AND (
                          LENGTH(a.content) >= 500
                          OR a.created_at < NOW() - INTERVAL '2 hours'
                          OR COALESCE(a.enrichment_status, '') IN (
                              'enriched', 'failed', 'inaccessible'
                          )
                      )
                      AND {short_complete}
                      {pass_sql}
                      {sig}
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog entity_extraction count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_sentiment_analysis_pending() -> int:
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    ml_ready = sql_ml_ready_and_content_bounds()
    pass_sql = ""
    if phase_backlog_uses_pass_marker("sentiment_analysis"):
        pass_sql = f" AND ({sql_article_pass_null('sentiment_analysis', 'a')}) "
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.articles a
                    WHERE a.sentiment_score IS NULL
                      AND COALESCE((a.metadata #>> '{{pipeline_skip,sentiment_analysis_skip}}')::boolean, false) = false
                      AND ({ml_ready})
                      {pass_sql}
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog sentiment_analysis count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_quality_scoring_pending() -> int:
    """Articles pending quality scoring — includes pass marker guard to exclude articles
    that already completed their required phase pipeline (avoids double-counting in Monitor)."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    ml_ready = sql_ml_ready_and_content_bounds()
    pass_sql = ""
    if phase_backlog_uses_pass_marker("quality_scoring"):
        pass_sql = f" AND ({sql_article_pass_null('quality_scoring', 'a')}) "
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.articles a
                    WHERE a.quality_score IS NULL
                      AND COALESCE((a.metadata #>> '{{pipeline_skip,quality_scoring_skip}}')::boolean, false) = false
                      AND ({ml_ready})
                      {pass_sql}
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog quality_scoring count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_storyline_processing_pending() -> int:
    """Active storylines with articles but short/absent analysis summary (matches storyline_processing)."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.storylines s
                    WHERE s.status = 'active'
                      AND EXISTS (
                          SELECT 1 FROM {schema}.storyline_articles sa
                          WHERE sa.storyline_id = s.id
                      )
                      AND LENGTH(
                          TRIM(COALESCE(s.analysis_summary, '') || COALESCE(s.master_summary, ''))
                      ) < 100
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog storyline_processing count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_topic_clustering_pending() -> int:
    """Articles awaiting a first successful topic_clustering pass (or legacy graduation backlog)."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    try:
        from api.config.settings import (
            topic_clustering_backlog_uses_pass_marker,
            topic_clustering_graduation_confidence,
        )

        use_pass = topic_clustering_backlog_uses_pass_marker()
        conf = float(topic_clustering_graduation_confidence())
    except Exception:
        use_pass = True
        conf = 0.88
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                if use_pass:
                    cur.execute(
                        f"""
                        SELECT COUNT(*)
                        FROM {schema}.articles a
                        WHERE a.content IS NOT NULL
                          AND LENGTH(a.content) > 100
                          AND (a.metadata->'pipeline'->'topic_clustering'->>'last_pass_at') IS NULL
                        """
                    )
                else:
                    cur.execute(
                        f"""
                        SELECT COUNT(*) FROM (
                            SELECT a.id
                            FROM {schema}.articles a
                            LEFT JOIN {schema}.article_topic_assignments ata
                              ON a.id = ata.article_id
                            WHERE a.content IS NOT NULL
                              AND LENGTH(a.content) > 100
                            GROUP BY a.id
                            HAVING COUNT(ata.id) = 0
                                OR COALESCE(AVG(ata.confidence_score), 0) < %s
                        ) t
                        """,
                        (conf,),
                    )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog topic_clustering count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_timeline_generation_pending() -> int:
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.storylines s
                    WHERE s.status = 'active'
                      AND EXISTS (
                          SELECT 1 FROM {schema}.storyline_articles sa
                          WHERE sa.storyline_id = s.id
                      )
                      AND (
                          s.timeline_summary IS NULL
                          OR LENGTH(COALESCE(s.timeline_summary, '')) < 100
                      )
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog timeline_generation count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_storyline_discovery_pending() -> int:
    """Newest-N full-lane articles per schema not on any storyline — matches discovery fetch + signal."""
    try:
        from services.ai_storyline_discovery import STORYLINE_DISCOVERY_ARTICLE_LIMIT as cap
    except Exception:
        cap = 10000
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    pass_sql = ""
    if phase_backlog_uses_pass_marker("storyline_discovery"):
        pass_sql = f" AND ({sql_article_pass_null('storyline_discovery', 'a')}) "
    _ord = sql_order_created_at()
    try:
        from api.shared.article_signal_gate import sql_article_signal_full_lane_and

        for schema in get_pipeline_schema_names_active():
            sig = sql_article_signal_full_lane_and("a", schema)
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '5s'")
                cur.execute(
                    f"""
                    WITH cand AS (
                        SELECT a.id FROM {schema}.articles a
                        WHERE COALESCE(a.metadata->>'content_kind', '') <> 'research_paper'
                          {sig}
                        ORDER BY a.created_at {_ord}
                        LIMIT %s
                    )
                    SELECT COUNT(*) FROM {schema}.articles a
                    INNER JOIN cand ON cand.id = a.id
                    WHERE NOT EXISTS (
                        SELECT 1 FROM {schema}.storyline_articles sa
                        WHERE sa.article_id = a.id
                    )
                    {pass_sql}
                    """,
                    (cap,),
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog storyline_discovery count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_storyline_assembly_pending() -> int:
    """Unlinked articles only for domains above per-domain assembly threshold."""
    try:
        from services.storyline_assembly_service import (
            count_unlinked_articles,
            domains_needing_assembly,
        )

        domains = domains_needing_assembly()
        if not domains:
            return 0
        return sum(count_unlinked_articles(dk) for dk in domains)
    except Exception as e:
        logger.debug("backlog storyline_assembly count: %s", e)
        return 0


def _count_proactive_detection_pending() -> int:
    """Recent full-lane unlinked articles (72h) — matches proactive_detection candidate query."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    try:
        from api.shared.article_signal_gate import sql_article_signal_full_lane_and

        for schema in get_pipeline_schema_names_active():
            sig = sql_article_signal_full_lane_and("a", schema)
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '5s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.articles a
                    LEFT JOIN {schema}.storyline_articles sa ON sa.article_id = a.id
                    WHERE COALESCE(a.published_at, a.created_at) >= NOW() - INTERVAL '72 hours'
                      AND sa.article_id IS NULL
                      AND COALESCE(a.metadata->>'content_kind', '') <> 'research_paper'
                      {sig}
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog proactive_detection count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_storyline_automation_pending() -> int:
    """Storylines with ``automation_enabled`` (recurring pool the phase rotates through, not one-shot work)."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.storylines
                    WHERE automation_enabled = true
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog storyline_automation count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_storyline_review_queue_pending() -> int:
    """Pending rows in public.storyline_article_suggestions (operator curation pressure)."""
    by_domain = get_storyline_review_queue_pending_by_domain()
    return sum(by_domain.values())


def get_storyline_review_queue_pending_by_domain() -> dict[str, int]:
    """Pending suggestion rows grouped by domain_key (operator curation pressure)."""
    conn = _get_conn()
    if not conn:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            cur.execute(
                """
                SELECT domain_key, COUNT(*) FROM public.storyline_article_suggestions
                WHERE status = 'pending'
                GROUP BY domain_key
                """
            )
            return {str(row[0]): int(row[1] or 0) for row in cur.fetchall() if row[0]}
    except Exception as e:
        logger.debug("backlog storyline_review_queue count: %s", e)
        return {}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_storyline_review_queue_score_completeness() -> dict[str, int]:
    """Breakdown of pending suggestions by score completeness.

    Returns dict with keys:
      - fully_scored: all five scores > 0
      - partial_scored: any of relevance/semantic/keyword == 0 (but combined exists)
      - no_combined: pending rows missing combined_score entirely
    """
    conn = _get_conn()
    if not conn:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE relevance_score > 0 AND semantic_score > 0
                        AND keyword_score > 0 AND combined_score IS NOT NULL),
                    COUNT(*) FILTER (WHERE combined_score IS NOT NULL
                        AND (relevance_score <= 0 OR semantic_score <= 0
                             OR keyword_score <= 0)),
                    COUNT(*) FILTER (WHERE combined_score IS NULL)
                FROM public.storyline_article_suggestions
                WHERE status = 'pending'
                """
            )
            row = cur.fetchone()
            return {
                "fully_scored": int(row[0] or 0),
                "partial_scored": int(row[1] or 0),
                "no_combined": int(row[2] or 0),
            }
    except Exception as e:
        logger.debug("backlog score_completeness count: %s", e)
        return {}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_storyline_review_queue_orphan_count() -> int:
    """Count pending suggestions whose article_id has been purged from the domain.

    Orphans silently vanish from all fetch/join queries but inflate the pending count.
    """
    conn = _get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            # Collect active domain schemas first
            schema_list = get_pipeline_schema_names_active()
            if not schema_list:
                return 0

            # Build UNION ALL across all active domain schemas to check article existence
            subqueries = []
            for s in schema_list:
                subqueries.append(f"SELECT id FROM {s}.articles")
            union_sql = " UNION ALL ".join(subqueries)

            cur.execute(
                f"""
                SELECT COUNT(*) FROM public.storyline_article_suggestions
                WHERE status = 'pending'
                  AND article_id NOT IN ({union_sql})
                """,
            )
            return int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.debug("backlog orphan count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_storyline_review_queue_pending_by_domain() -> dict[str, int]:
    """Pending suggestion rows grouped by domain_key (operator curation pressure)."""
    conn = _get_conn()
    if not conn:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            cur.execute(
                """
                SELECT domain_key, COUNT(*) FROM public.storyline_article_suggestions
                WHERE status = 'pending'
                GROUP BY domain_key
                """
            )
            return {str(row[0]): int(row[1] or 0) for row in cur.fetchall() if row[0]}
    except Exception as e:
        logger.debug("backlog storyline_review_queue count: %s", e)
        return {}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_rag_enhancement_pending() -> int:
    """Storylines due for RAG enhancement (stale or never enhanced)."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.storylines s
                    WHERE s.status = 'active'
                      AND EXISTS (
                          SELECT 1 FROM {schema}.storyline_articles sa
                          WHERE sa.storyline_id = s.id
                      )
                      AND (
                          s.rag_enhanced_at IS NULL
                          OR s.rag_enhanced_at < NOW() - INTERVAL '1 hour'
                      )
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog rag_enhancement count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def count_claims_to_facts_pending_for_burndown() -> int | None:
    """
    Promotable-hint backlog for daytime C2F burndown enter/exit (not the wide batch_candidate pool).

    Returns None on DB error/timeout — caller should fall back to cached scheduler pending.
    """
    try:
        from api.config.runtime import env_str
        from services.claim_extraction_service import (
            build_claims_to_facts_backlog_where_suffix,
            get_claims_to_facts_min_confidence,
        )

        if env_str("CLAIMS_TO_FACTS_DAYTIME_BURNDOWN_USE_PROMOTABLE_HINT", "true").lower() in (
            "0",
            "false",
            "no",
            "off",
        ):
            return None
        min_conf = float(get_claims_to_facts_min_confidence())
        suffix = build_claims_to_facts_backlog_where_suffix(promotable_hint=True)
    except Exception:
        return None
    conn = _get_conn()
    if not conn:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '20s'")
            cur.execute(
                """
                SELECT COUNT(*) FROM intelligence.extracted_claims ec
                WHERE ec.confidence >= %s
                """
                + suffix,
                (min_conf,),
            )
            return int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.debug("burndown claims_to_facts promotable_hint count: %s", e)
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_claims_to_facts_pending() -> int:
    """Unpromoted high-confidence claims for Monitor (see ``build_claims_to_facts_backlog_where_suffix``).

    Default ``CLAIMS_TO_FACTS_BACKLOG_COUNT_MODE=promotable_hint``: excludes generic subjects and requires
    an exact-resolution signal (context mention, profile canonical/display, or article_entities name),
    so the number tracks work closer to what can promote without fuzzy/trgm. Use ``batch_candidate``
    for the larger SQL-candidate pool (pre-resolution, still excludes generic subjects and uses merged-id
    guard when ``CLAIMS_TO_FACTS_CHECK_MERGED_SOURCE_IDS`` is on).
    """
    try:
        from services.claim_extraction_service import (
            build_claims_to_facts_backlog_where_suffix,
            get_claims_to_facts_min_confidence,
        )

        min_conf = float(get_claims_to_facts_min_confidence())
        suffix = build_claims_to_facts_backlog_where_suffix()
    except Exception:
        min_conf = 0.75
        suffix = """
  AND NOT EXISTS (
    SELECT 1 FROM intelligence.versioned_facts vf
    WHERE vf.metadata->>'source_claim_id' = ec.id::text
  )
"""
    conn = _get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '30s'")
            cur.execute(
                """
                SELECT COUNT(*) FROM intelligence.extracted_claims ec
                WHERE ec.confidence >= %s
                """
                + suffix,
                (min_conf,),
            )
            return int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.debug("backlog claims_to_facts count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_entity_profile_sync_pending() -> int:
    """entity_canonical rows without intelligence.old_entity_to_new mapping (per domain).

    Completion is structural (mapping row exists); there is no separate pass marker."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    try:
        for domain_key, schema in pipeline_url_schema_pairs():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '5s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.entity_canonical ec
                    WHERE NOT EXISTS (
                        SELECT 1 FROM intelligence.old_entity_to_new o
                        WHERE o.domain_key = %s AND o.old_entity_id = ec.id
                    )
                    """,
                    (domain_key,),
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog entity_profile_sync count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_entity_enrichment_pending() -> int:
    """1 if get_entity_profile_ids_to_enrich finds work, else 0 (cheap presence check)."""
    try:
        from services.entity_enrichment_service import get_entity_profile_ids_to_enrich

        ids = get_entity_profile_ids_to_enrich(limit=1)
        return 1 if ids else 0
    except Exception as e:
        logger.debug("backlog entity_enrichment count: %s", e)
        return 0


def _count_event_extraction_pending() -> int:
    """Articles eligible for v5 event extraction (timeline_processed)."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    pass_sql = ""
    if phase_backlog_uses_pass_marker("event_extraction"):
        pass_sql = f" AND ({sql_article_pass_null('event_extraction', 'a')}) "
    try:
        from api.shared.article_signal_gate import sql_article_signal_full_lane_and

        for schema in get_pipeline_schema_names_active():
            sig = sql_article_signal_full_lane_and("a", schema)
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '3s'")
                cur.execute(
                    f"""
                    SELECT COUNT(*) FROM {schema}.articles a
                    WHERE a.timeline_processed = false
                      AND COALESCE((a.metadata #>> '{{pipeline_skip,event_extraction_skip}}')::boolean, false) = false
                      AND a.content IS NOT NULL
                      AND LENGTH(a.content) > 100
                      AND (
                          a.processing_status = 'completed'
                          OR a.enrichment_status IN ('completed', 'enriched')
                      )
                      {pass_sql}
                      {sig}
                    """
                )
                total += int(cur.fetchone()[0] or 0)
        return total
    except Exception as e:
        logger.debug("backlog event_extraction count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_entity_dossier_compile_pending() -> int:
    """entity_profiles missing dossier or dossier older than stale window (matches dossier_compiler schedule)."""
    conn = _get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '8s'")
            cur.execute(
                """
                SELECT COUNT(*) FROM intelligence.entity_profiles ep
                LEFT JOIN intelligence.entity_dossiers ed
                  ON ed.domain_key = ep.domain_key AND ed.entity_id = ep.canonical_entity_id
                WHERE ep.canonical_entity_id IS NOT NULL
                  AND (ed.id IS NULL OR ed.compilation_date < CURRENT_DATE - INTERVAL '7 days')
                """
            )
            return int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.debug("backlog entity_dossier_compile count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_story_enhancement_pending() -> int:
    """Hot-queue depth for ``run_enhancement_cycle`` (fact_change_log + story_update_queue only).

    This is **not** storyline historical memory completeness — long arcs live in
    versioned_facts, chronological_events, and story_entity_index (see storyline_historical_context_service).
    Entity enrichment and profile-build backlog are separate phases.
    """
    conn = _get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '5s'")
            cur.execute(
                """
                SELECT
                  COALESCE((SELECT COUNT(*) FROM intelligence.fact_change_log WHERE processed = FALSE), 0)
                + COALESCE((SELECT COUNT(*) FROM intelligence.story_update_queue WHERE processed = FALSE), 0)
                AS n
                """
            )
            row = cur.fetchone()
            return int(row[0] or 0) if row else 0
    except Exception as e:
        logger.debug("backlog story_enhancement queues: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_storyline_synthesis_pending() -> int:
    """Storylines with 3+ articles needing first synthesis or re-synthesis (matches _execute_storyline_synthesis)."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    try:
        for schema in get_pipeline_schema_names_active():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '5s'")
                try:
                    cur.execute(
                        f"""
                        SELECT COUNT(*) FROM {schema}.storylines s
                        INNER JOIN (
                            SELECT storyline_id FROM {schema}.storyline_articles
                            GROUP BY storyline_id HAVING COUNT(*) >= 3
                        ) sa ON sa.storyline_id = s.id
                        WHERE s.synthesized_content IS NULL
                           OR EXISTS (
                             SELECT 1 FROM {schema}.storyline_articles sa2
                             JOIN {schema}.articles a ON a.id = sa2.article_id
                             WHERE sa2.storyline_id = s.id
                               AND a.created_at > COALESCE(s.synthesized_at, '1970-01-01'::timestamptz)
                           )
                        """
                    )
                    total += int(cur.fetchone()[0] or 0)
                except Exception:
                    try:
                        cur.execute(
                            f"""
                            SELECT COUNT(*) FROM {schema}.storylines s
                            INNER JOIN (
                                SELECT storyline_id FROM {schema}.storyline_articles
                                GROUP BY storyline_id HAVING COUNT(*) >= 3
                            ) sa ON sa.storyline_id = s.id
                            WHERE s.synthesized_content IS NULL
                            """
                        )
                        total += int(cur.fetchone()[0] or 0)
                    except Exception as e2:
                        logger.debug(
                            "backlog storyline_synthesis count schema=%s: %s", schema, e2
                        )
        return total
    except Exception as e:
        logger.debug("backlog storyline_synthesis count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_legislative_references_backlog() -> int:
    """Politics/legal articles without a legislative_article_scans row (bill-citation pass)."""
    try:
        from api.shared.database import get_db_connection_context
        from api.shared.domain_registry import is_valid_domain_key, resolve_domain_schema
        from services.legislative_reference_service import (
            LEGISLATIVE_SCAN_DOMAIN_KEYS,
            SCAN_ARTICLE_DAYS,
        )
    except Exception as e:
        logger.debug("legislative_references backlog import: %s", e)
        return 0
    total = 0
    try:
        with get_db_connection_context() as conn:
            with conn.cursor() as cur:
                for dk in LEGISLATIVE_SCAN_DOMAIN_KEYS:
                    if not is_valid_domain_key(dk):
                        continue
                    schema = resolve_domain_schema(dk)
                    cur.execute(
                        f"""
                        SELECT COUNT(*) FROM {schema}.articles a
                        WHERE (a.enrichment_status IS NULL OR a.enrichment_status != 'removed')
                          AND a.created_at > NOW() - INTERVAL '{int(SCAN_ARTICLE_DAYS)} days'
                          AND NOT EXISTS (
                              SELECT 1 FROM intelligence.legislative_article_scans s
                              WHERE s.domain_key = %s AND s.article_id = a.id
                          )
                        """,
                        (dk,),
                    )
                    total += int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.debug("legislative_references backlog query: %s", e)
        return 0
    return total


def _count_graph_connection_distillation_pending() -> int:
    """Pending rows in intelligence.graph_connection_proposals (merge / associate / hyperedge)."""
    try:
        from services.graph_connection_queue_service import count_pending_graph_connection_proposals

        return int(count_pending_graph_connection_proposals())
    except Exception as e:
        logger.debug("backlog graph_connection_distillation count: %s", e)
        return 0


def _count_extracted_claims_dedupe_pending() -> int:
    """Duplicate extracted_claims rows that would be deleted this cycle."""
    try:
        from services.extracted_claims_dedupe_service import count_duplicate_extracted_claim_rows

        return int(count_duplicate_extracted_claim_rows() or 0)
    except Exception as e:
        logger.debug("backlog extracted_claims_dedupe count: %s", e)
        return 0


def _count_event_deduplication_pending() -> int:
    """chronological_events not yet assigned a canonical_event_id (public or per-schema)."""
    conn = _get_conn()
    if not conn:
        return 0
    total = 0
    try:
        schemas: list[str] = ["public"]
        try:
            schemas.extend(get_pipeline_schema_names_active())
        except Exception:
            pass
        seen: set[str] = set()
        for schema in schemas:
            if schema in seen:
                continue
            seen.add(schema)
            try:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL statement_timeout = '3s'")
                    cur.execute(
                        f"""
                        SELECT COUNT(*) FROM {schema}.chronological_events
                        WHERE canonical_event_id IS NULL
                        """
                    )
                    total += int(cur.fetchone()[0] or 0)
            except Exception:
                continue
        return total
    except Exception as e:
        logger.debug("backlog event_deduplication count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_story_continuation_pending() -> int:
    """Unlinked CE due for recheck — same due predicate as process_recent_events.

    Uses ``continuation_recheck_due_sql`` so Monitor pending matches selection
    (not raw unlinked-only, which includes backoff-held rows).
    """
    from services.story_continuation_service import continuation_recheck_due_sql

    conn = _get_conn()
    if not conn:
        return 0
    try:
        due_sql, due_params = continuation_recheck_due_sql("ce")
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            cur.execute(
                f"""
                SELECT COUNT(*)
                FROM public.chronological_events ce
                WHERE (ce.storyline_id IS NULL OR TRIM(COALESCE(ce.storyline_id::text, '')) = '')
                  AND {due_sql}
                """,
                due_params,
            )
            return int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.debug("backlog story_continuation count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_event_coherence_review_pending() -> int:
    """Open tracked_events never reviewed or last review older than 7 days."""
    conn = _get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            cur.execute(
                """
                SELECT COUNT(*) FROM intelligence.tracked_events
                WHERE end_date IS NULL
                  AND (
                    analysis->>'last_coherence_review' IS NULL
                    OR BTRIM(analysis->>'last_coherence_review') = ''
                    OR (
                      (analysis->>'last_coherence_review') ~ '^[0-9]{4}-'
                      AND (analysis->>'last_coherence_review')::timestamptz
                          < NOW() - INTERVAL '7 days'
                    )
                  )
                """
            )
            return int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.debug("backlog event_coherence_review count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_cross_domain_synthesis_pending() -> int:
    """Interval-only phase — no pipeline pending counter; skip empty scheduler ticks."""
    return 0


def _count_claim_subject_gap_refresh_pending() -> int:
    """Catalog refresh due when any open gap row is older than 6h (cheap EXISTS)."""
    conn = _get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '2s'")
            cur.execute(
                """
                SELECT 1
                FROM intelligence.claim_subject_gap_catalog
                WHERE status = 'open' AND unpromoted_claim_count > 0
                LIMIT 1
                """
            )
            if cur.fetchone():
                return 1
            cur.execute(
                """
                SELECT 1
                WHERE NOT EXISTS (
                    SELECT 1 FROM intelligence.claim_subject_gap_catalog LIMIT 1
                )
                OR (
                    SELECT MAX(last_refreshed_at)
                    FROM intelligence.claim_subject_gap_catalog
                ) < NOW() - INTERVAL '6 hours'
                """
            )
            return 1 if cur.fetchone() else 0
    except Exception as e:
        logger.debug("backlog claim_subject_gap_refresh count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_pattern_recognition_pending() -> int:
    """Interval-only until a row backlog exists."""
    return 0


def _count_research_paper_profiling_pending() -> int:
    """Profiles awaiting LLM axes (pending/failed extraction_status)."""
    conn = _get_conn()
    if not conn:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            cur.execute(
                """
                SELECT COUNT(*)::bigint
                FROM intelligence.research_paper_profiles
                WHERE extraction_status IN ('pending', 'failed')
                """
            )
            return int(cur.fetchone()[0] or 0)
    except Exception as e:
        logger.debug("backlog research_paper_profiling count: %s", e)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _count_claim_evidence_appraisal_pending() -> int:
    """Literature docs due for claim_evidence_appraisal (enabled path)."""
    try:
        from services.claim_evidence_appraisal_service import (
            count_claim_evidence_appraisal_due,
            is_enabled,
        )

        if not is_enabled():
            return 0
        return int(count_claim_evidence_appraisal_due() or 0)
    except Exception as e:
        logger.debug("backlog claim_evidence_appraisal count: %s", e)
        return 0


# Phases that should be skipped when backlog is 0 (avoid empty cycles)
# document_processing omitted so it runs on interval even if backlog count is wrong (e.g. DB timeout)
# content_refinement_queue omitted: must run on interval when idle so automation history updates;
# empty queue completes in milliseconds.
SKIP_WHEN_EMPTY = frozenset({
    "content_enrichment",
    "context_sync",
    "event_tracking",
    "claim_extraction",
    "entity_profile_build",
    "investigation_report_refresh",
    "pending_db_flush",
    "nightly_enrichment_context",
    "metadata_enrichment",
    "ml_processing",
    "entity_extraction",
    "sentiment_analysis",
    "quality_scoring",
    "storyline_processing",
    "topic_clustering",
    "timeline_generation",
    "storyline_discovery",
    "proactive_detection",
    "storyline_assembly",
    "storyline_automation",
    "rag_enhancement",
    "event_extraction",
    "claims_to_facts",
    "legislative_references",
    "entity_profile_sync",
    "entity_enrichment",
    "entity_dossier_compile",
    "story_enhancement",
    "storyline_synthesis",
    "graph_connection_distillation",
    "extracted_claims_dedupe",
    "event_deduplication",
    "story_continuation",
    "event_coherence_review",
    "research_paper_profiling",
    "claim_evidence_appraisal",
    "cross_domain_synthesis",
    "claim_subject_gap_refresh",
    "pattern_recognition",
})

_missing_skip_pending = SKIP_WHEN_EMPTY - RAW_PENDING_COUNT_KEYS
if _missing_skip_pending:
    raise RuntimeError(
        "backlog_metrics: SKIP_WHEN_EMPTY contains phases not in RAW_PENDING_COUNT_KEYS "
        f"(scheduler would starve them): {sorted(_missing_skip_pending)}. "
        "Add counts to _get_raw_pending_counts and extend RAW_PENDING_COUNT_KEYS."
    )

# When backlog exceeds this, use backlog-mode interval so we run more often
BACKLOG_HIGH_THRESHOLD = batch_limits.BACKLOG_HIGH_THRESHOLD
# Effective min interval (seconds) when in backlog mode (high backlog)
BACKLOG_MODE_INTERVAL = batch_limits.BACKLOG_MODE_INTERVAL
# When any backlog > 0, use this so we don't wait full interval between runs (run as soon as eligible)
BACKLOG_ANY_INTERVAL = batch_limits.BACKLOG_ANY_INTERVAL


def get_all_phase_pending_statuses(
    phase_names: set[str],
) -> dict[str, bool | None]:
    """Check pending-work status for multiple phases in one pass.

    Uses the pipeline-phase pass-marker registry for an efficient single-pass query.
    For any requested phase *not* covered by a registered marker (legacy gap), falls back to that
    phase's individual legacy count function and maps ``count > 0`` to ``True``.
    """
    from services.pipeline_phase_registry import (
        get_markers_for_phases,
        get_pass_marker_check_sql_by_schema,
    )

    markers = get_markers_for_phases(phase_names, marker_kind="pending_work")
    covered: set[str] = set()
    result: dict[str, bool | None] = {}

    if markers:
        sql_clauses: list[str] = []
        for m in markers:
            ph = m["phase_name"]
            if ph not in phase_names:
                continue
            clauses_by_schema = get_pass_marker_check_sql_by_schema(m, "exists")
            for _schema, clause in clauses_by_schema.items():
                sql_clauses.append(clause)

        if sql_clauses:
            combined = " OR ".join(f"({c})" for c in sql_clauses)
            query = f"""
                SELECT COUNT(*) FROM (
                    SELECT 1 WHERE {combined}
                ) q
            """
            try:
                conn = _get_conn()
                if conn:
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL statement_timeout = '5s'")
                        cur.execute(query)
                        row = cur.fetchone()
                        has_any = bool(int(row[0] or 0)) if row else False
                        for m in markers:
                            ph = m["phase_name"]
                            if ph in phase_names:
                                covered.add(ph)
                                result[ph] = has_any if sql_clauses else None
            except Exception as e:
                logger.debug("get_all_phase_pending_statuses pass-marker query failed: %s", e)

    legacy_counts = {}
    to_check_legacy: set[str] = phase_names - covered
    if to_check_legacy:
        legacy_counts = _dispatch_legacy_pending(to_check_legacy)

    for ph in phase_names:
        if ph not in result and ph not in covered:
            count_val = legacy_counts.get(ph)
            if isinstance(count_val, int):
                result[ph] = count_val > 0
            else:
                result[ph] = None

    return result


def _dispatch_legacy_pending(phase_names: set[str]) -> dict[str, int | None]:
    """Dispatch individual legacy ``_count_*_pending`` callers for uncovered phases."""
    _legacy_dispatch: dict[str, tuple] = {
        "claim_extraction": (_count_claim_extraction_pending, ("domain_key",)),
        "entity_profile_build": (_count_entity_profile_build_pending, ("is_valid",)),
        "investigative_refresh": (_count_investigative_report_refresh_pending, ()),
        "pending_db_flush": (_count_pending_db_flush_pending, ("table_name",)),
        "nightly_enrichment_context": (_count_nightly_enrichment_context_pending, ("last_processed",)),
        "metadata_enrichment": (_count_metadata_enrichment_pending, (),),
        "ml_processing": (_count_ml_processing_pending, ("processed",)),
        "entity_extraction": (_count_entity_extraction_pending, ()),
        "sentiment_analysis": (_count_sentiment_analysis_pending, ()),
        "quality_scoring": (_count_quality_scoring_pending, ()),
        "storyline_processing": (_count_storyline_processing_pending, ()),
        "topic_clustering": (_count_topic_clustering_pending, ()),
        "timeline_generation": (_count_timeline_generation_pending, ()),
        "storyline_discovery": (_count_storyline_discovery_pending, ()),
        "proactive_detection": (_count_proactive_detection_pending, ()),
        "storyline_assembly": (_count_storyline_assembly_pending, ()),
        "storyline_automation": (_count_storyline_automation_pending, ("automation_enabled",)),
        "rag_enhancement": (_count_rag_enhancement_pending, ()),
        "event_extraction": (_count_event_extraction_pending, ()),
        "claims_to_facts": (_count_claims_to_facts_pending, ()),
        "legislative_references": (_count_legislative_references_pending, ()),
        "entity_profile_sync": (_count_entity_profile_sync_pending, ("is_valid",)),
        "entity_enrichment": (_count_entity_enrichment_pending, (),),
        "entity_dossier_compile": (_count_entity_dossier_compile_pending, ("domain_key",)),
        "story_enhancement": (_count_story_enhancement_pending, (),),
        "storyline_synthesis": (_count_storyline_synthesis_pending, ()),
        "graph_connection_distillation": (_count_graph_connection_distillation_pending, (),),
        "extracted_claims_dedupe": (_count_extracted_claims_dedupe_pending, ()),
        "event_deduplication": (_count_event_deduplication_pending, ()),
        "story_continuation": (_count_story_continuation_pending, (),),
        "event_coherence_review": (_count_event_coherence_review_pending, ()),
        "research_paper_profiling": (_count_research_paper_profiling_pending, ()),
        "claim_evidence_appraisal": (_count_claim_evidence_appraisal_pending, ()),
    }

    result: dict[str, int | None] = {}
    for ph in phase_names:
        entry = _legacy_dispatch.get(ph)
        if entry is None:
            continue
        fn, _args = entry
        try:
            result[ph] = fn()
        except Exception as e:
            logger.debug("backlog legacy count for %s failed: %s", ph, e)
            result[ph] = None
    return result