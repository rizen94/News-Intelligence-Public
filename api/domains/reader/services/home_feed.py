"""
Reader home feed: News / Current Events / One-offs with StoryUnit fields.

News = storyline material updates when the bridge is healthy; otherwise (and always
alongside) recent domain articles with a usable dek. Storyline rows still exclude
membership-only ``last_article_added_at`` bumps.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from cachetools import TTLCache

from api.shared.database import get_ui_db_connection_context
from api.shared.domain_registry import (
    get_active_domain_keys,
    pipeline_url_schema_pairs,
    resolve_domain_schema,
)

from api.shared.article_processing_gates import article_spine_work_expected

from .expected_dates import extract_expected_dates

logger = logging.getLogger(__name__)

NEWS_WINDOW_HOURS = 72
READ_WPM = 220
# Recent articles always merged into News (lookback + classify window for raw rows).
READER_RECENT_ARTICLE_HOURS = float(os.environ.get("READER_RECENT_ARTICLE_HOURS", "168") or "168")
# Section=news only: skip vault/morning/briefing injects (latency under DB pool pressure).
READER_HOME_LIGHT_NEWS = (os.environ.get("READER_HOME_LIGHT_NEWS", "1") or "1").strip().lower() in (
    "1",
    "true",
    "yes",
)
# Artificial Intelligence: one paper (or a thin 1–2 article cluster) is an explainer
# one-off, not an evolving storyline. Multi-source arcs stay on News/Current.
AI_RESEARCH_ONE_OFF_MAX_ARTICLES = 2
AI_DOMAIN_KEY = "artificial-intelligence"

# Quality signal constants for home feed ranking and gating
# Note: tier numbering is INVERTED — tier 1 = best (score ≥ 0.8), tier 4 = worst (< 0.4).
# HIGH_QUALITY_ONLY = True means this filter keeps only tiers 1–3 (scores ≥ 0.4)
# and drops tier 4 (the "min tier" in the code skips tiers numbered < the threshold,
# which are the better-quality ones due to inverted numbering).
MIN_QUALITY_TIER = 4                    # keep tiers below this number → tiers 1-3 pass, tier 4 skipped
HIGH_QUALITY_ONLY = True                # when True, only high-quality storylines appear on home feed
ANCHOR_WEIGHT_MULTIPLIER = 1.05         # +5% score boost for 'anchor_class' rank stories
NARRATIVE_PHASE_NO_SHOW = ("phase_0",)  # don't surface phase_0 / pre-intake items


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)

_HOME_CACHE_TTL = float(os.environ.get("READER_HOME_CACHE_TTL", "120"))
_HOME_CACHE_MAX = 64
# Thread-safe TTL-backed dict with automatic LRU eviction on size overflow.
_HOME_CACHE: TTLCache = TTLCache(maxsize=_HOME_CACHE_MAX, ttl=_HOME_CACHE_TTL)
# Hit / miss tracking (thread-safe Counter).
_HOME_CACHE_STATS: Counter = Counter()


def _home_cache_hot_keys() -> list[str]:
    """Return the keys that deserve pre-warming on startup.

    These are the top-traffic combos that readers hit first after a restart —
    the default News view, Current Events, One-offs and Research pages.
    """
    keys = [
        "*|all|1|12",  # default news/current/one-off/research combo page
        "*|news|1|12",
        "*|current_events|1|12",
        "*|one_offs|1|12",
        "*|research|1|12",
    ]
    for dk in ("politics", "finance", "legal", "medicine", "artificial-intelligence"):
        for sec in ("news", "current_events", "one_offs", "research"):
            keys.append(f"{dk}|{sec}|1|12")
    return keys


def _cache_key(domain: str | None, section: str | None, page: int, page_size: int) -> str:
    return f"{domain or '*'}|{section or 'all'}|{page}|{page_size}"


def cache_get_public(key: str) -> dict[str, Any] | None:
    """Thread-safe TTL lookup.  Returns the payload or *None* on miss/expiry."""
    raw = _HOME_CACHE.get(key)
    if raw is not None:
        _HOME_CACHE_STATS["hits"] += 1
    else:
        _HOME_CACHE_STATS["misses"] += 1
    return raw


def cache_set_public(key: str, payload: dict[str, Any]) -> None:
    """Thread-safe TTL insert (TTLCache evicts oldest on overflow via LRU)."""
    if _HOME_CACHE_TTL <= 0:
        return
    _HOME_CACHE[key] = payload
    # Track the set so we know it's alive.


def get_cache_stats() -> dict[str, int]:
    """Return hit / miss counts as a plain dict (suitable for JSON responses)."""
    return {
        "hits": _HOME_CACHE_STATS["hits"],
        "misses": _HOME_CACHE_STATS["misses"],
        "hit_rate": (
            _HOME_CACHE_STATS["hits"] / max(1, _HOME_CACHE_STATS["hits"] + _HOME_CACHE_STATS["misses"]) * 100
        ),
        "current_size": len(_HOME_CACHE),
        "ttl_seconds": _HOME_CACHE_TTL,
        "max_size": _HOME_CACHE_MAX,
    }


def cache_clear_all() -> None:
    """Clear the entire home feed cache (useful for tests / admin)."""
    del _HOME_CACHE[:]
    _HOME_CACHE_STATS["hits"] = 0
    _HOME_CACHE_STATS["misses"] = 0


# -- helpers ---------------------------------------------------------------

def key_to_section(key: str) -> str | None:
    """Extract the *section* segment from a TTLCache key for warm_home_cache.

    Key format: ``{domain or '*'}|{section or 'all'}|{page}|{page_size}``
    Returns ``"all"`` (treated as default/None) for the combo page, else the
    section token so we can pass it to :func:`build_reader_home`.
    """
    return _parse_cache_key(key)[1]


def _parse_cache_key(key: str) -> tuple[str | None, str | None, int, int]:
    parts = key.split("|")
    domain = None if not parts or parts[0] in ("", "*") else parts[0]
    sec_raw = parts[1] if len(parts) >= 2 else "all"
    section = None if sec_raw in ("", "all") else sec_raw
    page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 1
    page_size = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 12
    return domain, section, page, page_size


async def warm_home_cache() -> None:
    """Pre-warm top home-feed keys so first readers don't hammer the DB.

    Called once from the main.py lifespan after pools are ready.  Runs on an
    executor thread to avoid blocking the event loop and is fully tolerant of
    failures (empty lists, transient errors, etc.).
    """
    import asyncio

    keys = _home_cache_hot_keys()
    for key in keys:
        try:
            await asyncio.to_thread(_warm_single_internal, key)
        except Exception as exc:
            logger.debug("home-cache pre-warm %s skipped: %s", key, exc)


def _warm_single_internal(key: str) -> None:
    """Warm a single key on the event-loop executor thread."""
    from contextlib import suppress

    domain, section, page, page_size = _parse_cache_key(key)
    with suppress(Exception):
        result = build_reader_home(domain, page=page, page_size=page_size, section=section)
        cache_set_public(key, result)


def _as_aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_editorial(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError):
            return {}
    return {}


def _dek_from_row(
    editorial: dict[str, Any],
    description: str | None,
    title: str,
    *,
    document_status: str | None = None,
) -> str:
    from api.shared.llm_text_sanitize import sanitize_reader_dek

    def _as_text(raw: Any) -> str:
        if raw is None:
            return ""
        if isinstance(raw, list):
            parts = [str(x).strip() for x in raw if str(x).strip()]
            return "; ".join(parts[:3])
        return str(raw).strip()

    status = str(document_status or "")
    prefer_analysis = status in (
        "package_projected",
        "desk_promoted",
        "refined",
        "rag_analyzed",
    )
    candidates = [
        editorial.get("lede"),
        editorial.get("analysis") if prefer_analysis else None,
        editorial.get("what"),
        description,
    ]
    for raw in candidates:
        cleaned = sanitize_reader_dek(_as_text(raw), title=title, max_length=280)
        if cleaned:
            return cleaned
    return ""


def _read_minutes(text: str, article_count: int = 0) -> int:
    words = max(len((text or "").split()), article_count * 180)
    return max(1, min(45, math.ceil(words / READ_WPM)))


def _updated_label(dt: datetime | None) -> str:
    if not dt:
        return ""
    aware = _as_aware(dt)
    if not aware:
        return ""
    delta = _utcnow() - aware
    hours = int(delta.total_seconds() // 3600)
    if hours < 1:
        return "Updated just now"
    if hours < 24:
        return f"Updated {hours}h ago"
    days = hours // 24
    if days == 1:
        return "Updated yesterday"
    return f"Updated {days}d ago"


def _resolve_domain_pairs(domain: str | None) -> list[tuple[str, str]]:
    pairs = list(pipeline_url_schema_pairs())
    if not pairs:
        pairs = [(dk, resolve_domain_schema(dk)) for dk in get_active_domain_keys()]
    if domain:
        key = domain.strip().lower()
        pairs = [(dk, sch) for dk, sch in pairs if dk == key]
    return pairs


def _normalize_section(section: str | None) -> str | None:
    key = (section or "").strip().lower()
    if key in ("news",):
        return "news"
    if key in ("current", "current_events"):
        return "current_events"
    if key in ("one_offs", "one-offs"):
        return "one_offs"
    if key == "research":
        return "research"
    return None


def _story_unit(
    *,
    section_label: str,
    headline: str,
    dek: str,
    domain: str,
    storyline_id: int,
    updated_at: datetime | None,
    article_count: int,
    badges: list[str],
    quality_score: float | None = None,
    rank_weight: float | None = None,
    thumb_url: str | None = None,
    announced_on: str | None = None,
    expected_on: str | None = None,
    date_precision: str | None = None,
    surface_kind: str,
    href: str | None = None,
) -> dict[str, Any]:
    """Lean StoryUnit for list/home endpoints (omit null optional fields)."""
    body_for_read = f"{headline} {dek}"
    unit: dict[str, Any] = {
        "section_label": section_label,
        "headline": headline,
        "dek": dek,
        "domain": domain,
        "storyline_id": storyline_id,
        "updated_label": _updated_label(updated_at),
        "updated_at": updated_at.isoformat() if updated_at else None,
        "read_minutes": _read_minutes(body_for_read, article_count),
        "badges": badges,
        "article_count": article_count,
        "surface_kind": surface_kind,
        "href": href or f"/storylines/{domain}/{storyline_id}",
    }
    if quality_score is not None:
        unit["quality_score"] = round(quality_score, 3)
    if rank_weight is not None:
        unit["rank_weight"] = round(rank_weight, 4)
    if thumb_url:
        unit["thumb_url"] = thumb_url
    if announced_on:
        unit["announced_on"] = announced_on
    if expected_on:
        unit["expected_on"] = expected_on
    if date_precision:
        unit["date_precision"] = date_precision
    return unit


def _article_id_sets_for_storylines(
    domain_key: str,
    storyline_ids: list[int],
) -> dict[int, set[int]]:
    if not storyline_ids:
        return {}
    schema = resolve_domain_schema(domain_key)
    out: dict[int, set[int]] = {int(s): set() for s in storyline_ids}
    try:
        with get_ui_db_connection_context() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT storyline_id, article_id
                    FROM {schema}.storyline_articles
                    WHERE storyline_id = ANY(%s)
                    """,
                    (list(storyline_ids),),
                )
                for sid, aid in cur.fetchall() or []:
                    out.setdefault(int(sid), set()).add(int(aid))
    except Exception as e:
        logger.debug("article id sets: %s", e)
    return out


def _jaccard_sets(a: set[int], b: set[int]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def _apply_vault_hub_feed_hygiene(
    items: list[dict[str, Any]],
    *,
    domain_filter: str | None = None,
    inject_hubs: bool = True,
    overlap_threshold: float = 0.35,
) -> list[dict[str, Any]]:
    """Inject vault_hub cards; fold near-dupe hub members under their hub."""
    try:
        from services.vault_cluster_hub_service import (
            list_cluster_hubs,
            storyline_ids_indexed_by_hubs,
            vault_cluster_hubs_enabled,
        )
    except Exception:
        return items
    if not vault_cluster_hubs_enabled():
        return items

    hubs = list_cluster_hubs(
        domain_key=domain_filter, limit=40, resolve_members=True
    )
    if not hubs:
        return items

    by_domain_index: dict[str, dict[int, list[dict[str, Any]]]] = {}
    for h in hubs:
        dk = str(h.get("domain_key") or "politics")
        if domain_filter and dk != domain_filter:
            continue
        if dk not in by_domain_index:
            by_domain_index[dk] = storyline_ids_indexed_by_hubs(dk)

    feed_sids_by_domain: dict[str, list[int]] = {}
    for it in items:
        if it.get("surface_kind") == "vault_hub":
            continue
        dk = str(it.get("domain") or "")
        sid = int(it.get("storyline_id") or 0)
        if not dk or sid <= 0:
            continue
        idx = by_domain_index.get(dk) or {}
        if sid in idx:
            feed_sids_by_domain.setdefault(dk, []).append(sid)

    art_sets: dict[tuple[str, int], set[int]] = {}
    for dk, sids in feed_sids_by_domain.items():
        for sid, arts in _article_id_sets_for_storylines(dk, sids).items():
            art_sets[(dk, sid)] = arts

    hub_activity: list[tuple[int, dict[str, Any], list[dict[str, Any]]]] = []
    for h in hubs:
        dk = str(h.get("domain_key") or "politics")
        if domain_filter and dk != domain_filter:
            continue
        members = set(
            int(x)
            for x in (
                h.get("resolved_member_storyline_ids")
                or h.get("member_storyline_ids")
                or []
            )
        )
        present = [
            it
            for it in items
            if int(it.get("storyline_id") or 0) in members and it.get("domain") == dk
        ]
        if present:
            hub_activity.append((len(present), h, present))
    hub_activity.sort(key=lambda x: -x[0])

    folded_keys: set[tuple[str, int]] = set()

    for _n, h, present in hub_activity:
        present_sorted = sorted(
            present,
            key=lambda it: it.get("updated_at") or "",
            reverse=True,
        )
        if not present_sorted:
            continue
        keep = present_sorted[0]
        keep_sid = int(keep["storyline_id"])
        dk = str(keep["domain"])
        keep_arts = art_sets.get((dk, keep_sid), set())
        for other in present_sorted[1:]:
            oid = int(other["storyline_id"])
            oarts = art_sets.get((dk, oid), set())
            if _jaccard_sets(keep_arts, oarts) >= overlap_threshold or (
                keep_arts and oarts and len(keep_arts & oarts) >= 3
            ):
                folded_keys.add((dk, oid))

    filtered: list[dict[str, Any]] = []
    for it in items:
        if it.get("surface_kind") == "vault_hub":
            filtered.append(it)
            continue
        key = (str(it.get("domain") or ""), int(it.get("storyline_id") or 0))
        if key in folded_keys:
            continue
        filtered.append(it)

    if not inject_hubs or not hub_activity:
        return filtered

    hub_units: list[dict[str, Any]] = []
    for _n, h, _present in hub_activity[:5]:
        ck = h.get("cluster_key") or str(h["id"])
        member_n = int(
            h.get("active_member_count")
            if h.get("active_member_count") is not None
            else len(h.get("member_storyline_ids") or [])
        )
        updated = None
        if h.get("updated_at"):
            try:
                updated = _as_aware(datetime.fromisoformat(str(h["updated_at"])))
            except Exception:
                updated = None
        from api.shared.llm_text_sanitize import sanitize_reader_dek, sanitize_reader_prose

        brief = (h.get("current_brief") or "").strip()
        headline = h.get("title") or ck
        dek = (
            sanitize_reader_dek(brief, title=str(headline), max_length=240)
            if brief
            else f"Situation index — {member_n} related episodes."
        )
        if not dek:
            dek = f"Situation index — {member_n} related episodes."
        brief_clean = (
            sanitize_reader_prose(brief, title=str(headline), max_length=4000)
            if brief
            else ""
        )
        hub_unit = _story_unit(
            section_label="Situation",
            headline=headline,
            dek=dek,
            domain=str(h.get("domain_key") or "politics"),
            storyline_id=0,
            updated_at=updated,
            article_count=member_n,
            badges=["situation"],
            surface_kind="vault_hub",
            href=h.get("href") or f"/hubs/{ck}",
        )
        hub_unit["cluster_key"] = ck
        hub_unit["hub_id"] = int(h["id"])
        if brief_clean:
            hub_unit["current_brief"] = brief_clean
        hub_units.append(hub_unit)

    # Place primary hub after the lead story when present
    if not filtered:
        return hub_units + filtered
    return [filtered[0]] + hub_units + filtered[1:]


def _inject_daily_briefing_lead(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """No-op: morning brief is not a news article.

    Stories from the morning slate are injected as ``storyline_expansion`` units
    via ``_inject_morning_expansion_catalog`` (each links to its storyline reader).
    The daily briefing markdown stays in the vault / MemPalace diary for operators.
    """
    return [
        it
        for it in items
        if it.get("surface_kind") != "daily_briefing"
    ]


def _filter_units_by_domain(
    units: list[dict[str, Any]], domain_filter: str | None
) -> list[dict[str, Any]]:
    if not domain_filter:
        return units
    key = domain_filter.strip().lower()
    return [u for u in units if str(u.get("domain") or "").strip().lower() == key]


def _morning_expansion_units(
    *, lane_filter: str | None = None, domain_filter: str | None = None
) -> list[dict[str, Any]]:
    """Build StoryUnits from morning expansions (optional lane filter)."""
    from datetime import date, datetime

    from services.vault_notes_registry_service import list_morning_expansions

    expansions = list_morning_expansions(
        briefing_day=date.today().isoformat(), limit=40
    )
    if not expansions:
        expansions = list_morning_expansions(briefing_day=None, limit=40)

    out: list[dict[str, Any]] = []
    for ex in expansions:
        dk = str(ex.get("domain_key") or "politics")
        sid = int(ex.get("object_id") or 0)
        if sid <= 0:
            continue
        lane = str(ex.get("briefing_lane") or "new")
        if lane not in ("ongoing", "new"):
            lane = "new"
        if lane_filter and lane != lane_filter:
            continue
        updated_at = None
        raw_u = ex.get("note_updated_at")
        if isinstance(raw_u, datetime):
            updated_at = raw_u
        elif isinstance(raw_u, str) and raw_u:
            try:
                updated_at = datetime.fromisoformat(raw_u.replace("Z", "+00:00"))
            except ValueError:
                updated_at = None
        from api.shared.llm_text_sanitize import sanitize_reader_dek

        headline = ex.get("title") or f"Storyline {sid}"
        dek = (
            sanitize_reader_dek(
                ex.get("summary_md") or "",
                title=str(headline),
                max_length=280,
            )
            or "Morning expansion ready."
        )
        from api.shared.storyline_id_lineage import reader_storyline_href, resolve_canonical_storyline_id

        canonical = resolve_canonical_storyline_id(dk, sid)
        href = reader_storyline_href(dk, sid)
        if not href or canonical <= 0:
            continue
        unit = _story_unit(
            section_label="Ongoing" if lane == "ongoing" else "New of note",
            headline=headline,
            dek=dek,
            domain=dk,
            storyline_id=canonical,
            updated_at=updated_at,
            article_count=0,
            badges=[lane],
            surface_kind="storyline_expansion",
            href=href,
        )
        unit["briefing_lane"] = lane
        unit["vault_path"] = ex.get("vault_path")
        unit["summary_md"] = dek if dek != "Morning expansion ready." else None
        out.append(unit)
    return _filter_units_by_domain(out, domain_filter)


def _inject_morning_expansion_catalog(
    items: list[dict[str, Any]], *, domain_filter: str | None = None
) -> list[dict[str, Any]]:
    """News lead: new-of-note expansions (ongoing arcs live under Current Events)."""
    catalog = _morning_expansion_units(lane_filter="new", domain_filter=domain_filter)
    # If manager marked nothing as new, still surface a short mixed slate on News.
    if not catalog:
        catalog = _morning_expansion_units(lane_filter=None, domain_filter=domain_filter)[:8]
    if not catalog:
        return _inject_daily_briefing_lead(items)

    rest = [
        it
        for it in items
        if it.get("surface_kind") not in ("daily_briefing", "storyline_expansion")
    ]
    seen = {(u["domain"], u["storyline_id"]) for u in catalog}
    rest_f = [
        it
        for it in rest
        if (it.get("domain"), it.get("storyline_id")) not in seen
    ]
    return catalog + rest_f


def _priority_current_event_units(
    *, limit: int = 40, domain_filter: str | None = None
) -> list[dict[str, Any]]:
    """Current Events from biggest / freshest / longest-running vault event notes."""
    from datetime import datetime

    from services.vault_notes_registry_service import list_priority_current_event_arcs

    arcs = list_priority_current_event_arcs(limit=limit)
    out: list[dict[str, Any]] = []
    for arc in arcs:
        dk = str(arc.get("domain_key") or "politics")
        sid = int(arc.get("storyline_id") or arc.get("object_id") or 0)
        if sid <= 0:
            continue
        updated_at = None
        raw_u = arc.get("note_updated_at")
        if isinstance(raw_u, datetime):
            updated_at = raw_u
        elif isinstance(raw_u, str) and raw_u:
            try:
                updated_at = datetime.fromisoformat(raw_u.replace("Z", "+00:00"))
            except ValueError:
                updated_at = None
        from api.shared.llm_text_sanitize import sanitize_reader_dek

        age_days = int(arc.get("age_days") or 0)
        note_chars = int(arc.get("note_chars") or 0)
        badges = ["ongoing"]
        if note_chars >= 2500:
            badges.append("deep")
        if age_days >= 14:
            badges.append("long-running")
        headline = arc.get("title") or f"Storyline {sid}"
        dek = (
            sanitize_reader_dek(
                arc.get("summary_md") or "",
                title=str(headline),
                max_length=280,
            )
            or "Living vault coverage for this arc."
        )
        from api.shared.storyline_id_lineage import reader_storyline_href, resolve_canonical_storyline_id

        canonical = resolve_canonical_storyline_id(dk, sid)
        href = reader_storyline_href(dk, sid)
        if not href or canonical <= 0:
            continue
        unit = _story_unit(
            section_label="Ongoing",
            headline=headline,
            dek=dek,
            domain=dk,
            storyline_id=canonical,
            updated_at=updated_at,
            article_count=0,
            badges=badges,
            surface_kind="storyline_expansion",
            href=href,
        )
        unit["briefing_lane"] = "ongoing"
        unit["vault_path"] = arc.get("vault_path")
        unit["summary_md"] = (
            dek if dek != "Living vault coverage for this arc." else None
        )
        unit["note_chars"] = note_chars
        unit["age_days"] = age_days
        out.append(unit)
    return _filter_units_by_domain(out, domain_filter)


def _inject_morning_ongoing_into_current(
    items: list[dict[str, Any]], *, domain_filter: str | None = None
) -> list[dict[str, Any]]:
    """Current Events lead: weightiest vault event notes as storyline articles."""
    catalog = _priority_current_event_units(limit=40, domain_filter=domain_filter)
    if not catalog:
        # Fallback to morning ongoing lane if vault weight ranking is empty.
        catalog = _morning_expansion_units(
            lane_filter="ongoing", domain_filter=domain_filter
        )
    if not catalog:
        return items
    rest = [
        it
        for it in items
        if it.get("surface_kind") != "storyline_expansion"
    ]
    seen = {(u["domain"], u["storyline_id"]) for u in catalog}
    rest_f = [
        it
        for it in rest
        if (it.get("domain"), it.get("storyline_id")) not in seen
    ]
    return catalog + rest_f


def _fetch_candidate_rows(cur, schema: str, domain_key: str, since: datetime) -> list[dict[str, Any]]:
    """Pull recent non-merged storylines with editorial + hierarchy signals.

    Filter to 1000 storylines *before* the LATERAL aggregate. Joining
    ``storyline_articles`` first forces a per-row nested loop across the
    whole unmerged set (USB IOPS). ``idx_*_sa_storyline_added_at`` then
    covers only the shortlist.

    Candidate window raised from 200 → 1000 (row count) and recency from
    90 → 365 days to accommodate sparse update cadences. Domains like AI,
    Legal, Medicine cluster infrequently; most storylines remain valid long
    after their last refinement timestamp.
    """
    cur.execute(
        f"""
        SELECT
            s.id,
            s.title,
            s.description,
            s.status,
            s.updated_at,
            s.last_refinement,
            s.editorial_document,
            s.document_status,
            s.article_count,
            s.parent_storyline_id,
            COALESCE(s.is_mega_storyline, FALSE) AS is_mega_storyline,
            s.created_at,
            s.story_kind,
            s.quality_score,
            s.narrative_gate_phase,
            agg.last_article_added_at,
            COALESCE(agg.articles_21d, 0) AS articles_21d
        FROM (
            SELECT s0.*
            FROM {schema}.storylines s0
            WHERE s0.merged_into_id IS NULL
              AND COALESCE(s0.status, 'active') NOT IN ('archived', 'merged', 'deleted')
              AND (
                    s0.updated_at >= %s - INTERVAL '365 days'
                 OR (s0.last_refinement IS NOT NULL AND s0.last_refinement >= %s - INTERVAL '365 days')
                 OR EXISTS (
                        SELECT 1
                        FROM {schema}.storyline_articles sa0
                        WHERE sa0.storyline_id = s0.id
                          AND sa0.added_at >= %s - INTERVAL '365 days'
                    )
              )
            ORDER BY s0.updated_at DESC NULLS LAST
            LIMIT 1000
        ) s
        LEFT JOIN LATERAL (
            SELECT
                MAX(sa.added_at) AS last_article_added_at,
                COUNT(*) FILTER (
                    WHERE sa.added_at >= %s - INTERVAL '21 days'
                ) AS articles_21d
            FROM {schema}.storyline_articles sa
            WHERE sa.storyline_id = s.id
        ) agg ON TRUE
        """,
        (since, since, since, since),
    )
    cols = [d[0] for d in cur.description]
    rows = []
    for tup in cur.fetchall():
        row = dict(zip(cols, tup))
        rows.append(row)
    return rows
def _fetch_candidate_rows(cur, schema: str, domain_key: str, since: datetime) -> list[dict[str, Any]]:
    """Pull recent non-merged storylines with editorial + hierarchy signals.

    Filter to 1000 storylines *before* the LATERAL aggregate. Joining
    ``storyline_articles`` first forces a per-row nested loop across the
    whole unmerged set (USB IOPS). ``idx_*_sa_storyline_added_at`` then
    covers only the shortlist.
    
    Candidate window raised from 200 → 1000 (row count) and recency from
    90 → 365 days to accommodate sparse update cadences. Domains like AI,
    Legal, Medicine cluster infrequently; most storylines remain valid long
    after their last refinement timestamp.
    """
    cur.execute(
        f"""
        SELECT
            s.id,
            s.title,
            s.description,
            s.status,
            s.updated_at,
            s.last_refinement,
            s.editorial_document,
            s.document_status,
            s.article_count,
            s.parent_storyline_id,
            COALESCE(s.is_mega_storyline, FALSE) AS is_mega_storyline,
            s.created_at,
            s.story_kind,
            s.quality_score,
            s.narrative_gate_phase,
            agg.last_article_added_at,
            COALESCE(agg.articles_21d, 0) AS articles_21d
        FROM (
            SELECT s0.*
            FROM {schema}.storylines s0
            WHERE s0.merged_into_id IS NULL
              AND COALESCE(s0.status, 'active') NOT IN ('archived', 'merged', 'deleted')
              AND (
                    s0.updated_at >= %s - INTERVAL '365 days'
                 OR (s0.last_refinement IS NOT NULL AND s0.last_refinement >= %s - INTERVAL '365 days')
                 OR EXISTS (
                        SELECT 1
                        FROM {schema}.storyline_articles sa0
                        WHERE sa0.storyline_id = s0.id
                          AND sa0.added_at >= %s - INTERVAL '365 days'
                    )
              )
            ORDER BY s0.updated_at DESC NULLS LAST
            LIMIT 1000
        ) s
        LEFT JOIN LATERAL (
            SELECT
                MAX(sa.added_at) AS last_article_added_at,
                COUNT(*) FILTER (
                    WHERE sa.added_at >= %s - INTERVAL '21 days'
                ) AS articles_21d
            FROM {schema}.storyline_articles sa
            WHERE sa.storyline_id = s.id
        ) agg ON TRUE
        """,
        (since, since, since, since),
    )
    cols = [d[0] for d in cur.description]
    rows = []
    for tup in cur.fetchall():
        row = dict(zip(cols, tup))
        row["domain"] = domain_key
        rows.append(row)
    return rows


def _fetch_raw_article_candidates(cur, schema: str, domain_key: str, since: datetime) -> list[dict[str, Any]]:
    """Recent domain articles for News — always loaded alongside storyline candidates.

    Wraps ``{schema}.articles`` into storyline-shaped dicts for ``classify_and_build_feeds``.
    Unbridged articles are preferred (NOT EXISTS on ``storyline_articles``) to limit duplicates.
    """
    lookback_h = max(1.0, float(READER_RECENT_ARTICLE_HOURS))
    lookback_interval = f"{int(lookback_h)} hours"

    # Fetch recent articles not yet bridged to any storyline.
    try:
        cur.execute(
            f"""
            SELECT a.id, a.title,
                   COALESCE(
                       NULLIF(TRIM(a.summary), ''),
                       LEFT(COALESCE(a.content, ''), 480),
                       ''
                   ) AS description,
                   COALESCE(COALESCE(a.published_at, a.created_at), %s) AS updated_at,
                   1 AS article_count,
                   NULL::text AS parent_storyline_id,
                   FALSE AS is_mega_storyline,
                   COALESCE(a.created_at, %s) AS created_at,
                   '' AS story_kind,
                   a.quality_score,
                   a.quality_tier,
                   a.enrichment_status,
                   LENGTH(COALESCE(a.content, '')) AS content_length,
                   '' AS narrative_gate_phase
            FROM {schema}.articles a
            WHERE COALESCE(a.published_at, a.created_at) >= NOW() - %s::interval
              AND NOT EXISTS (
                  SELECT 1 FROM {schema}.storyline_articles sa
                  WHERE sa.article_id = a.id
                    AND sa.added_at >= NOW() - INTERVAL '365 days'
              )
              AND (a.title IS NOT NULL AND LENGTH(a.title) > 3)
            ORDER BY COALESCE(a.published_at, a.created_at) DESC NULLS LAST
            LIMIT 80
            """,
            (since, since, lookback_interval),
        )
    except Exception as e:
        logger.debug("raw article candidates query failed for %s: %s", schema, e)
        return []

    cols = [d[0] for d in cur.description]
    rows: list[dict[str, Any]] = []
    now_utc = datetime.now(timezone.utc)
    for tup in cur.fetchall():
        art_id = int(tup[0])
        title = (tup[1] or "Untitled").strip()
        if not title or len(title) < 5:
            continue
        row = dict(zip(cols, tup))
        parent = row.get("parent_storyline_id")
        mapped = {
            "id": art_id,
            "title": title,
            "description": str(row.get("description") or ""),
            "status": "active",
            "updated_at": _as_aware(row.get("updated_at")),
            "last_refinement": None,
            "editorial_document": None,
            "document_status": None,
            "article_count": int(row.get("article_count") or 1),
            "parent_storyline_id": int(parent) if parent not in (None, "") else None,
            "is_mega_storyline": False,
            "created_at": _as_aware(row.get("created_at")) or now_utc,
            "story_kind": str(row.get("story_kind") or "").strip() or "",
            "quality_score": row.get("quality_score"),
            "quality_tier": row.get("quality_tier"),
            "enrichment_status": row.get("enrichment_status"),
            "content_length": int(row.get("content_length") or 0),
            "narrative_gate_phase": str(row.get("narrative_gate_phase") or ""),
            "domain": domain_key,
            "_is_raw_article": True,
        }
        rows.append(mapped)
    return rows


def _batch_open_tracked(
    cur,
    pairs: list[tuple[str, int]],
) -> set[tuple[str, int]]:
    """Return {(domain, storyline_id)} with an open tracked-event hit (one query)."""
    if not pairs:
        return set()
    domains = sorted({dk for dk, _ in pairs})
    ids = sorted({sid for _, sid in pairs})
    id_strs = [str(i) for i in ids]

    # Detect which column exists on tracked_events (arc_state vs status)
    try:
        cur.execute(
            "SELECT EXISTS ("
            "  SELECT FROM information_schema.columns "
            "  WHERE table_name='tracked_events' AND column_name='arc_state'"
            ") AS has_arc"
        )
        has_arc = cur.fetchone()[0]
        arc_col = "arc_state" if has_arc else "status"
    except Exception:
        arc_col = "arc_state"

    try:
        cur.execute(
            f"""
            SELECT
                te.storyline_id::text,
                te.domain_keys,
                COALESCE(te.event_name, ''),
                COALESCE(te.event_type, ''),
                COALESCE(te.editorial_briefing, '')
            FROM intelligence.tracked_events te
            WHERE te.{arc_col} IS DISTINCT FROM 'closed'
              AND (
                    te.storyline_id = ANY(%s)
                 OR (te.domain_keys IS NOT NULL AND te.domain_keys && %s::text[])
              )
            """,
            (id_strs, domains),
        )
        events = cur.fetchall()
    except Exception as exc:
        logger.debug("batch tracked_events: %s", exc)
        return set()

    from api.shared.domain_registry import normalize_domain_key

    wanted = set(pairs)
    hits: set[tuple[str, int]] = set()
    for sid_raw, dkeys, ename, etype, brief in events:
        blob = f"{ename} {etype} {brief}".lower()
        dkey_list = [normalize_domain_key(str(k)) for k in (dkeys or []) if k]
        te_domain: str | None = None
        te_sid: str | None = None
        if sid_raw and ":" in str(sid_raw):
            left, right = str(sid_raw).split(":", 1)
            te_domain = normalize_domain_key(left.strip())
            te_sid = right.strip()
        for domain, sid in wanted:
            if (domain, sid) in hits:
                continue
            sid_s = str(sid)
            nd = normalize_domain_key(domain)
            if te_domain and te_sid:
                if te_domain == nd and te_sid == sid_s:
                    hits.add((domain, sid))
                continue
            text_ok = (
                f"#{sid_s}" in blob
                or f"storyline {sid_s}" in blob
                or f"storyline_id={sid_s}" in blob
            )
            if te_sid == sid_s and te_domain == nd and text_ok:
                hits.add((domain, sid))
                continue
            if nd not in dkey_list:
                continue
            if len(dkey_list) > 4:
                # Over-tagged tracked_events (all silos) — require explicit storyline in prose.
                if not text_ok:
                    continue
            elif not text_ok:
                continue
            hits.add((domain, sid))
    return hits



def classify_and_build_feeds(
    rows: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    check_tracked=None,
    include_news: bool = True,
    include_current: bool = True,
    include_one_offs: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """Pure-ish classification used by the route and unit tests."""
    now = _as_aware(now) or _utcnow()
    news_cutoff = now - timedelta(hours=NEWS_WINDOW_HOURS)
    news: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    one_offs: list[dict[str, Any]] = []

    for row in rows:
        editorial = _parse_editorial(row.get("editorial_document"))
        title = (row.get("title") or "Untitled").strip()
        dek = _dek_from_row(
            editorial,
            row.get("description"),
            title,
            document_status=row.get("document_status"),
        )
        domain = row["domain"]
        sid = int(row["id"])
        updated_at = _as_aware(row.get("updated_at"))
        last_refinement = _as_aware(row.get("last_refinement"))
        material_at = max(
            (t for t in (updated_at, last_refinement) if t is not None),
            default=None,
        )
        article_count = int(row.get("article_count") or 0)
        is_mega = bool(row.get("is_mega_storyline"))
        parent_id = row.get("parent_storyline_id")
        articles_21d = int(row.get("articles_21d") or 0)
        created_at = _as_aware(row.get("created_at"))
        age_days = (now - created_at).days if created_at else 0

        # -- Quality signals (Priority 1 + Priority 3) --
        qscore = row.get("quality_score")
        qscore_f: float | None = float(qscore) if qscore is not None else None
        
        # Derive quality tier from quality_score (matches rss_collector._quality_score_to_tier)
        quality_tier_int: int = 4  # default for None / unknown
        if qscore_f is not None:
            if qscore_f >= 0.8:
                quality_tier_int = 1
            elif qscore_f >= 0.6:
                quality_tier_int = 2
            elif qscore_f >= 0.4:
                quality_tier_int = 3
            else:
                quality_tier_int = 4
        
        narrative_phase = str(row.get("narrative_gate_phase") or "").strip().lower()

        # --- News: material update in 48h + non-empty dek ---
        status = str(row.get("status") or "active").lower()
        
        # Phase exclusion: don't surface pre-intake items (Priority 4)
        is_phase_blocked = narrative_phase in NARRATIVE_PHASE_NO_SHOW
        
        # --- Anchor-weighted rank score (Priority 1) ---
        anchor_score = (qscore_f or 0.0) * ANCHOR_WEIGHT_MULTIPLIER if qscore_f else None
        article_density = articles_21d / max(article_count, 1) if article_count > 0 else 0
        density_bonus = article_density * 0.08  # up to ~0.36 for dense clusters
        rank_weight_val = (anchor_score or 0.0) + density_bonus
        
        # --- Priority 3: Hard quality cutoff (tiered filtering) ---
        min_tier = MIN_QUALITY_TIER
        # Tier 1 = best, 4 = worst — skip tier 4 only (inverted tier numbering).
        is_raw = bool(row.get("_is_raw_article"))
        if qscore_f is not None and quality_tier_int >= min_tier and not is_raw:
            skip_news, skip_current, skip_one_off = True, True, (article_count > 0)
        else:
            skip_news = skip_current = skip_one_off = False
        recent_cutoff = now - timedelta(hours=READER_RECENT_ARTICLE_HOURS)
        if is_raw:
            is_news = bool(
                material_at
                and material_at >= recent_cutoff
                and dek
                and len(dek) >= 6
                and not skip_news
            )
        else:
            is_news = bool(
                material_at
                and material_at >= news_cutoff
                and dek
                and len(dek) >= 6
                and not is_mega
                and status not in ("dormant", "watching", "concluded", "completed", "failed")
                and not is_phase_blocked
            )
        # Reject shells / membership-only (material_at already excludes last_article_added_at alone)
        if is_news and article_count <= 0 and not editorial.get("lede"):
            is_news = False

        # --- Current events: intentional long arcs (not every mega bag) ---
        # Prefer tracked watches + parent trees + sustained cadence.
        # Bare is_mega alone flooded Current with kitchen-sink Bloomberg magnets.
        has_tracked = False
        if include_current and check_tracked:
            has_tracked = bool(check_tracked(domain, sid))
        is_current = bool(
            parent_id is not None
            or has_tracked
            or (
                age_days >= 21
                and articles_21d >= 5
                and article_count >= 8
                and not is_mega
            )
        )

        # --- One-offs: announcement-like, no ongoing arc ---
        dates: dict[str, Any] = {}
        announce_like = False
        if include_one_offs:
            blob = " ".join(
                filter(
                    None,
                    [
                        title,
                        dek,
                        row.get("description") or "",
                        editorial.get("when") or "",
                        editorial.get("outlook") or "",
                    ],
                )
            )
            dates = extract_expected_dates(blob, reference=now.date())
            announce_like = any(
                k in blob.lower()
                for k in (
                    "announce",
                    "launch",
                    "release",
                    "paper",
                    "report due",
                    "hearing scheduled",
                    "will unveil",
                    "scheduled for",
                )
            )
        is_one_off = bool(
            include_one_offs
            and (dates.get("expected_on") or dates.get("announced_on"))
            and not is_mega
            and parent_id is None
            and (announce_like or age_days < 21)
            and articles_21d <= 4
        )

        # AI research: thin clusters (1–2 sources/articles) are paper explainers → One-offs.
        # Always suppress News/Current for these, even when the one-offs rail is skipped.
        story_kind = (row.get("story_kind") or "").strip().lower()
        is_ai_research_one_off = bool(
            (
                story_kind == "one_off"
                or (
                    domain == AI_DOMAIN_KEY
                    and 1 <= article_count <= AI_RESEARCH_ONE_OFF_MAX_ARTICLES
                )
            )
            and not is_mega
            and parent_id is None
        )
        if is_ai_research_one_off:
            is_news = False
            is_current = False
            if include_one_offs:
                is_one_off = True
                if not dates.get("announced_on") and not dates.get("expected_on"):
                    # Prefer article drop date for calendar grouping when prose has no date.
                    announced = created_at or material_at or updated_at
                    if announced:
                        dates["announced_on"] = announced.date().isoformat()
                        dates["date_precision"] = "day"

        badges: list[str] = []
        # Priority 3: confidence badge based on quality tier
        if qscore_f is not None:
            if qscore_f >= 0.85:
                badges.append("High-confidence")
            elif quality_tier_int >= 2:
                badges.append("Mid-confidence")
            else:
                badges.append("Low-confidence")
        if is_news:
            badges.append("Updated")
            if material_at and (now - material_at) < timedelta(hours=6):
                badges.append("Breaking")
        if is_ai_research_one_off:
            badges = ["Paper"] if article_count <= 1 else ["Papers"]

        is_raw = bool(row.get("_is_raw_article"))
        surface = "recent_article" if is_raw else "news"
        if include_news and is_news and not skip_news:
            if is_raw:
                badges = ["Latest"]
                clen = int(row.get("content_length") or len(str(dek or "")))
                if not article_spine_work_expected(
                    "x" * clen,
                    row.get("enrichment_status"),
                    in_storyline=False,
                ):
                    badges = ["Brief", *badges]
                    rank_weight_val = (rank_weight_val or 0.0) * 0.4
                article_href = f"/{domain}/articles/{sid}"
            else:
                article_href = None
            news.append(
                _story_unit(
                    section_label="NEWS",
                    headline=title,
                    dek=dek,
                    domain=domain,
                    storyline_id=sid,
                    updated_at=material_at,
                    article_count=article_count,
                    badges=badges,
                    surface_kind=surface,
                    quality_score=qscore_f,
                    rank_weight=rank_weight_val,
                    href=article_href,
                )
            )

        if include_current and is_current and not skip_current:
            current.append(
                _story_unit(
                    section_label="CURRENT",
                    headline=title,
                    dek=dek or (row.get("description") or "")[:280],
                    domain=domain,
                    storyline_id=sid,
                    updated_at=material_at or updated_at,
                    article_count=article_count,
                    badges=["Live"] if has_tracked or is_mega else [],
                    surface_kind="current_events",
                    quality_score=qscore_f,
                    rank_weight=rank_weight_val,
                )
            )

        if include_one_offs and is_one_off and not skip_one_off and (dates.get("expected_on") or dates.get("announced_on")):
            one_offs.append(
                _story_unit(
                    section_label="ONE-OFF",
                    headline=title,
                    dek=dek or (row.get("description") or "")[:280],
                    domain=domain,
                    storyline_id=sid,
                    updated_at=material_at or updated_at,
                    article_count=article_count,
                    badges=badges if is_ai_research_one_off else [],
                    announced_on=dates.get("announced_on"),
                    expected_on=dates.get("expected_on"),
                    date_precision=dates.get("date_precision"),
                    surface_kind="one_off",
                    quality_score=qscore_f,
                    rank_weight=rank_weight_val,
                )
            )

    # Deduplicate by (domain, id) within each list; prefer richer dek
    def _dedupe(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[tuple[str, int]] = set()
        out: list[dict[str, Any]] = []
        for it in items:
            key = (it["domain"], it["storyline_id"])
            if key in seen:
                continue
            seen.add(key)
            out.append(it)
        return out

    # Anchor-weighted sort: rank_weight first (desc), updated_at as tiebreaker
    def _rank_then_date(item: dict) -> tuple[float | int, str, float]:
        rw = item.get("rank_weight")
        if rw is None or rw < 0:
            rw = -999
        
        # Use quality_score as secondary tiebreaker when rank_weight is equal
        quality_score = item.get("quality_score", 0.0)
        
        return (-rw, item.get("updated_at") or "", -quality_score)

    news = _dedupe(sorted(news, key=_rank_then_date))
    # Surface freshest material first (articles + storylines); editorial rank is secondary.
    news.sort(
        key=lambda it: (
            it.get("updated_at") or "",
            float(it.get("rank_weight") or 0),
        ),
        reverse=True,
    )
    current = _dedupe(sorted(current, key=_rank_then_date))
    one_offs = _dedupe(
        sorted(
            one_offs,
            key=lambda x: x.get("expected_on") or x.get("announced_on") or "",
        )
    )

    # Avoid showing the same lead in every rail: drop news items from current if already top news
    if include_news and include_current:
        news_ids = {(n["domain"], n["storyline_id"]) for n in news[:12]}
        current = [c for c in current if (c["domain"], c["storyline_id"]) not in news_ids]

    return {
        "news": news,
        "current_events": current,
        "one_offs": one_offs,
        "research": [],
    }


def _research_badges(facets: Any, subjects: Any) -> list[str]:
    badges: list[str] = ["Paper"]
    if isinstance(facets, dict):
        dep = str(facets.get("deployment_class") or "").lower()
        if dep in ("frontier", "local", "both"):
            badges.append(dep.capitalize() if dep != "both" else "Frontier+Local")
        models = facets.get("models") or []
        if isinstance(models, list) and models:
            badges.append("LLM" if any(
                str((m or {}).get("class") if isinstance(m, dict) else "").lower() == "llm"
                or "llm" in str(m).lower()
                for m in models[:5]
            ) else "Models")
    return badges[:4]


def _fetch_research_units(
    cur,
    pairs: list[tuple[str, str]],
    *,
    limit: int = 80,
) -> list[dict[str, Any]]:
    """Profile-backed research cards from intelligence.research_paper_profiles."""
    out: list[dict[str, Any]] = []
    domain_filter = [dk for dk, _ in pairs]
    if not domain_filter:
        return out
    try:
        cur.execute(
            """
            SELECT p.domain_key, p.article_id, p.research_question, p.findings_summary,
                   p.implications, p.domain_facets, p.subjects_studied, p.extracted_at,
                   p.arxiv_id, p.doi
            FROM intelligence.research_paper_profiles p
            WHERE p.extraction_status = 'done'
              AND p.domain_key = ANY(%s)
            ORDER BY COALESCE(p.extracted_at, p.updated_at) DESC NULLS LAST
            LIMIT %s
            """,
            (domain_filter, limit),
        )
        profile_rows = cur.fetchall()
        cols = [d[0] for d in cur.description]
    except Exception as e:
        logger.debug("research profiles query: %s", e)
        return out

    schema_by_domain = {dk: sch for dk, sch in pairs}
    profiles = [dict(zip(cols, tup)) for tup in profile_rows]

    # Batch article lookups per schema (avoid N+1)
    ids_by_schema: dict[str, list[int]] = {}
    for row in profiles:
        schema = schema_by_domain.get(row["domain_key"])
        if not schema:
            continue
        ids_by_schema.setdefault(schema, []).append(int(row["article_id"]))

    articles_by_schema: dict[str, dict[int, tuple[Any, ...]]] = {}
    for schema, aids in ids_by_schema.items():
        uniq = sorted(set(aids))
        try:
            cur.execute(
                f"""
                SELECT id, title, url, published_at, created_at
                FROM {schema}.articles
                WHERE id = ANY(%s)
                """,
                (uniq,),
            )
            articles_by_schema[schema] = {
                int(r[0]): r[1:] for r in cur.fetchall()
            }
        except Exception:
            articles_by_schema[schema] = {}

    for row in profiles:
        dk = row["domain_key"]
        schema = schema_by_domain.get(dk)
        if not schema:
            continue
        aid = int(row["article_id"])
        art = articles_by_schema.get(schema, {}).get(aid)
        if not art:
            continue
        title, url, published, created = art
        if not title:
            continue
        published = published or created
        dek = (row.get("research_question") or row.get("findings_summary") or "")[:280]
        facets = row.get("domain_facets")
        if isinstance(facets, str):
            try:
                facets = json.loads(facets)
            except Exception:
                facets = {}
        announced = None
        if published:
            pa = _as_aware(published)
            if pa:
                announced = pa.date().isoformat()
        href = url or f"/research?domain={dk}"
        out.append(
            _story_unit(
                section_label="RESEARCH",
                headline=title.strip(),
                dek=dek,
                domain=dk,
                storyline_id=aid,
                updated_at=_as_aware(row.get("extracted_at")) or _as_aware(published),
                article_count=1,
                badges=_research_badges(facets, row.get("subjects_studied")),
                announced_on=announced,
                date_precision="day" if announced else None,
                surface_kind="research",
                href=href,
            )
        )
    return out


def _paginate(items: list[dict[str, Any]], *, page: int, page_size: int) -> dict[str, Any]:
    total = len(items)
    page = max(1, int(page or 1))
    page_size = max(1, min(50, int(page_size or 12)))
    pages = max(1, math.ceil(total / page_size)) if total else 1
    if page > pages:
        page = pages
    start = (page - 1) * page_size
    end = start + page_size
    return {
        "items": items[start:end],
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": pages,
        "has_prev": page > 1,
        "has_next": page < pages,
    }


def _cache_key(domain: str | None, section: str | None, page: int, page_size: int) -> str:
    return f"{domain or '*'}|{section or 'all'}|{page}|{page_size}"


def _cache_get(key: str) -> dict[str, Any] | None:
    """Thread-safe TTL lookup (wraps public API for legacy callers)."""
    return cache_get_public(key)


def _cache_set(key: str, payload: dict[str, Any]) -> None:
    """Thread-safe TTL insert via TTLCache (handles LRU overflow automatically)."""
    cache_set_public(key, payload)


def build_reader_home(
    domain: str | None = None,
    *,
    page: int = 1,
    page_size: int = 12,
    section: str | None = None,
) -> dict[str, Any]:
    section_key = _normalize_section(section)
    ck = _cache_key(domain, section_key, page, page_size)
    cached = _cache_get(ck)
    if cached is not None:
        return cached

    pairs = _resolve_domain_pairs(domain)
    now = _utcnow()

    need_candidates = section_key != "research"
    need_research = section_key in (None, "research", "one_offs")
    include_news = section_key in (None, "news")
    include_current = section_key in (None, "current_events")
    include_one_offs = section_key in (None, "one_offs")
    need_tracked = include_current

    all_rows: list[dict[str, Any]] = []
    research: list[dict[str, Any]] = []
    feeds = {
        "news": [],
        "current_events": [],
        "one_offs": [],
        "research": [],
    }

    with get_ui_db_connection_context() as conn:
        with conn.cursor() as cur:
            if need_candidates:
                for domain_key, schema in pairs:
                    try:
                        all_rows.extend(_fetch_candidate_rows(cur, schema, domain_key, now))
                    except Exception as exc:
                        logger.warning("reader home skip domain %s: %s", domain_key, exc)
                        conn.rollback()

                # -- Recent unbridged articles (always merged into News) --
                for domain_key, schema in pairs:
                    try:
                        all_rows.extend(_fetch_raw_article_candidates(cur, schema, domain_key, now))
                    except Exception as exc:
                        logger.warning("reader home raw-fallback skip %s: %s", domain_key, exc)
                        conn.rollback()

                tracked_hits: set[tuple[str, int]] = set()
                if need_tracked and all_rows:
                    pairs_ids = [(str(r["domain"]), int(r["id"])) for r in all_rows]
                    tracked_hits = _batch_open_tracked(cur, pairs_ids)

                def _tracked(dk: str, sid: int) -> bool:
                    return (dk, sid) in tracked_hits

                feeds = classify_and_build_feeds(
                    all_rows,
                    now=now,
                    check_tracked=_tracked if need_tracked else None,
                    include_news=include_news,
                    include_current=include_current,
                    include_one_offs=include_one_offs,
                )

            if need_research:
                try:
                    research = _fetch_research_units(cur, pairs, limit=80)
                except Exception as exc:
                    logger.warning("reader research feed: %s", exc)
                    conn.rollback()
                    research = []

    # Cap raw pools before paging (keeps classify cheap for UI)
    news = feeds["news"][:80]
    current = feeds["current_events"][:80]
    one_offs = feeds["one_offs"][:80]

    light_news = READER_HOME_LIGHT_NEWS and section_key == "news"
    if not light_news:
        # Inject vault cluster hubs + demote near-dupe members under hubs
        try:
            news = _apply_vault_hub_feed_hygiene(news, domain_filter=domain)
            current = _apply_vault_hub_feed_hygiene(current, domain_filter=domain, inject_hubs=False)
        except Exception as hub_exc:
            logger.debug("vault hub feed hygiene: %s", hub_exc)

        # Morning expansion catalog for News (new-of-note) — not a briefing article
        try:
            news = _inject_morning_expansion_catalog(news, domain_filter=domain)
        except Exception as cat_exc:
            logger.debug("morning expansion catalog: %s", cat_exc)
        try:
            news = _inject_daily_briefing_lead(news)
        except Exception as brief_exc:
            logger.debug("daily briefing strip: %s", brief_exc)
    # Current Events: ongoing morning expansions as storyline articles
    try:
        current = _inject_morning_ongoing_into_current(current, domain_filter=domain)
    except Exception as cur_exc:
        logger.debug("morning ongoing into current: %s", cur_exc)

    # Dated research papers also appear on the One-offs calendar
    if include_one_offs:
        for ru in research:
            if ru.get("announced_on") or ru.get("expected_on"):
                one_offs.append(ru)
        # Dedupe one_offs after merge
        seen_oo: set[tuple[str, int, str]] = set()
        deduped_oo: list[dict[str, Any]] = []
        for it in one_offs:
            key = (it["domain"], it["storyline_id"], it.get("surface_kind") or "")
            if key in seen_oo:
                continue
            seen_oo.add(key)
            deduped_oo.append(it)
        one_offs = sorted(
            deduped_oo,
            key=lambda x: x.get("expected_on") or x.get("announced_on") or "",
        )[:80]

    news_page = _paginate(news, page=page, page_size=page_size)
    current_page = _paginate(current, page=page, page_size=page_size)
    one_offs_page = _paginate(one_offs, page=page, page_size=page_size)
    research_page = _paginate(research[:80], page=page, page_size=page_size)

    if section_key:
        if section_key == "current_events":
            paged = current_page
            key = "current_events"
        elif section_key == "one_offs":
            paged = one_offs_page
            key = "one_offs"
        elif section_key == "research":
            paged = research_page
            key = "research"
        else:
            paged = news_page
            key = "news"
        result = {
            "domain": domain,
            "generated_at": now.isoformat(),
            "news_window_hours": NEWS_WINDOW_HOURS,
            "section": key,
            key: paged["items"],
            "pagination": {
                "page": paged["page"],
                "page_size": paged["page_size"],
                "total": paged["total"],
                "total_pages": paged["total_pages"],
                "has_prev": paged["has_prev"],
                "has_next": paged["has_next"],
            },
            "nav_ids": [
                {"domain": it["domain"], "storyline_id": it["storyline_id"], "href": it["href"]}
                for it in paged["items"]
            ],
        }
        _cache_set(ck, result)
        return result

    result = {
        "domain": domain,
        "generated_at": now.isoformat(),
        "news_window_hours": NEWS_WINDOW_HOURS,
        "news": news_page["items"],
        "current_events": current_page["items"],
        "one_offs": one_offs_page["items"],
        "research": research_page["items"],
        "pagination": {
            "news": {
                "page": news_page["page"],
                "page_size": news_page["page_size"],
                "total": news_page["total"],
                "total_pages": news_page["total_pages"],
                "has_prev": news_page["has_prev"],
                "has_next": news_page["has_next"],
            },
            "current_events": {
                "page": current_page["page"],
                "page_size": current_page["page_size"],
                "total": current_page["total"],
                "total_pages": current_page["total_pages"],
                "has_prev": current_page["has_prev"],
                "has_next": current_page["has_next"],
            },
            "one_offs": {
                "page": one_offs_page["page"],
                "page_size": one_offs_page["page_size"],
                "total": one_offs_page["total"],
                "total_pages": one_offs_page["total_pages"],
                "has_prev": one_offs_page["has_prev"],
                "has_next": one_offs_page["has_next"],
            },
            "research": {
                "page": research_page["page"],
                "page_size": research_page["page_size"],
                "total": research_page["total"],
                "total_pages": research_page["total_pages"],
                "has_prev": research_page["has_prev"],
                "has_next": research_page["has_next"],
            },
        },
    }
    _cache_set(ck, result)
    return result
