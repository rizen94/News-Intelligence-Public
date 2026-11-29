"""GET /api/reader/situations — tracked arcs, narratives, optional vault hubs."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Query

from ..services.situations_index import build_situations_index

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/situations")
async def list_situations(
    domain: str = Query("politics"),
    limit: int = Query(40, ge=1, le=100),
):
    try:
        payload = build_situations_index(
            domain_key=domain,
            tracked_limit=limit,
            narrative_limit=limit,
            hub_limit=min(limit, 20),
        )
        if not payload.get("ok"):
            raise HTTPException(
                status_code=500,
                detail=payload.get("error") or "situations_index_failed",
            )
        return payload
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("list_situations failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc