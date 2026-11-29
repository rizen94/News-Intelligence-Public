"""Reader situations index — tracked arcs + narrative threads (+ optional vault hubs)."""

from __future__ import annotations

import logging
from typing import Any

from api.shared.database import get_ui_db_connection_context
from api.shared.domain_registry import normalize_domain_key, resolve_domain_schema
from api.shared.llm_text_sanitize import sanitize_reader_prose

logger = logging.getLogger(__name__)


def _snippet(text: str | None, *, max_len: int = 280) -> str | None:
    if not text or not str(text).strip():
        return None
    clean = sanitize_reader_prose(str(text), max_length=max_len)
    return clean or None


def _tracked_event_belongs_to_domain(
    request_domain: str,
    *,
    storyline_id: str | None,
    domain_keys: list[str] | None,
) -> bool:
    """Domain filter for situations index — avoid multi-silo tag soup listing everywhere."""
    req = normalize_domain_key(request_domain)
    raw = (storyline_id or "").strip()
    if ":" in raw:
        primary = normalize_domain_key(raw.split(":", 1)[0].strip())
        return primary == req
    keys = [normalize_domain_key(k) for k in (domain_keys or []) if k]
    if not keys:
        return False
    if len(keys) == 1:
        return keys[0] == req
    return req in keys and len(keys) <= 3


def _tracked_event_reader_href(
    *,
    domain_key: str,
    storyline_id: str | None,
) -> str:
    """
    Reader-facing link for a tracked event card (never admin/monitor).
    Prefer canonical storyline episode when ``storyline_id`` is set (``domain:123``).
    """
    from api.shared.domain_registry import normalize_domain_key
    from api.shared.storyline_id_lineage import reader_storyline_href

    raw = (storyline_id or "").strip()
    sl_domain = normalize_domain_key(domain_key)
    sl_id = 0
    if raw:
        if ":" in raw:
            left, right = raw.split(":", 1)
            sl_domain = normalize_domain_key(left.strip())
            try:
                sl_id = int(right.strip())
            except ValueError:
                sl_id = 0
        else:
            try:
                sl_id = int(raw)
            except ValueError:
                sl_id = 0
    if sl_id > 0:
        href = reader_storyline_href(sl_domain, sl_id)
        return href or f"/storylines/{sl_domain}/{sl_id}"
    return "/hubs"


def build_situations_index(
    *,
    domain_key: str,
    tracked_limit: int = 40,
    narrative_limit: int = 40,
    hub_limit: int = 20,
    include_vault_hubs: bool = True,
) -> dict[str, Any]:
    dk = (domain_key or "politics").strip().lower()
    schema = resolve_domain_schema(dk)
    tracked: list[dict[str, Any]] = []
    narratives: list[dict[str, Any]] = []
    hubs: list[dict[str, Any]] = []

    try:
        with get_ui_db_connection_context() as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '8s'")
                cur.execute(
                    """
                    SELECT id, event_type, event_name, arc_state,
                           COALESCE(global_narrative, editorial_briefing, '') AS narrative,
                           updated_at, domain_keys, storyline_id
                    FROM intelligence.tracked_events
                    WHERE %s = ANY(domain_keys)
                      AND (
                          NULLIF(TRIM(event_name), '') IS NOT NULL
                          OR NULLIF(TRIM(COALESCE(global_narrative, editorial_briefing, '')), '') IS NOT NULL
                      )
                    ORDER BY updated_at DESC NULLS LAST, id DESC
                    LIMIT %s
                    """,
                    (dk, int(tracked_limit)),
                )
                for row in cur.fetchall() or []:
                    eid, etype, ename, arc, narrative, upd, dkeys, sl_ref = row
                    if not _tracked_event_belongs_to_domain(
                        dk, storyline_id=sl_ref, domain_keys=list(dkeys or [])
                    ):
                        continue
                    title = (ename or etype or f"Event {eid}").strip()
                    tracked.append(
                        {
                            "id": int(eid),
                            "surface_kind": "tracked_event",
                            "title": title,
                            "dek": _snippet(narrative),
                            "event_type": etype,
                            "arc_state": arc,
                            "updated_at": upd.isoformat() if upd else None,
                            "domain_keys": list(dkeys or []),
                            "storyline_id": sl_ref,
                            "href": _tracked_event_reader_href(
                                domain_key=dk,
                                storyline_id=sl_ref,
                            ),
                        }
                    )

                cur.execute(
                    f"""
                    SELECT nt.id, nt.storyline_id, nt.summary, nt.created_at,
                           COALESCE(s.title, '') AS storyline_title,
                           COALESCE(s.article_count, 0)::int AS article_count
                    FROM intelligence.narrative_threads nt
                    LEFT JOIN {schema}.storylines s ON s.id = nt.storyline_id
                    WHERE nt.domain_key = %s
                    ORDER BY nt.created_at DESC NULLS LAST, nt.id DESC
                    LIMIT %s
                    """,
                    (dk, int(narrative_limit)),
                )
                for row in cur.fetchall() or []:
                    nid, sid, summary, created, stitle, acount = row
                    headline = (stitle or "").strip() or f"Narrative {nid}"
                    narratives.append(
                        {
                            "id": int(nid),
                            "surface_kind": "narrative_thread",
                            "storyline_id": int(sid) if sid is not None else None,
                            "title": headline,
                            "dek": _snippet(summary),
                            "article_count": int(acount or 0),
                            "created_at": created.isoformat() if created else None,
                            "href": f"/storylines/{dk}/{int(sid)}"
                            if sid is not None
                            else None,
                        }
                    )
    except Exception as exc:
        logger.warning("build_situations_index %s: %s", dk, exc)
        return {
            "ok": False,
            "domain": dk,
            "error": str(exc),
            "tracked_events": [],
            "narratives": [],
            "vault_hubs": [],
        }

    if include_vault_hubs:
        try:
            from services.vault_cluster_hub_service import list_cluster_hubs

            raw = list_cluster_hubs(
                domain_key=dk, limit=hub_limit, resolve_members=True
            )
            for h in raw:
                hubs.append(
                    {
                        "id": h.get("id"),
                        "surface_kind": "vault_hub",
                        "title": h.get("title") or h.get("cluster_key"),
                        "dek": _snippet(h.get("current_brief")),
                        "cluster_key": h.get("cluster_key"),
                        "active_member_count": h.get("active_member_count"),
                        "updated_at": h.get("updated_at"),
                        "href": h.get("href"),
                    }
                )
        except Exception as exc:
            logger.debug("situations vault hubs: %s", exc)

    return {
        "ok": True,
        "domain": dk,
        "tracked_events": tracked,
        "narratives": narratives,
        "vault_hubs": hubs,
        "counts": {
            "tracked_events": len(tracked),
            "narratives": len(narratives),
            "vault_hubs": len(hubs),
        },
    }