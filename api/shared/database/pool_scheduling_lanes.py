"""
Worker pool scheduling lanes: reserve checkout headroom for heavy drains.

UI/monitoring uses the separate UI pool (``get_ui_db_connection``). Worker pool is
split logically into:

  - **Heavy lane** (gpu_heavy / db_heavy drains): may use up to full worker max.
  - **Light lane** (cpu_light, short SQL): capped at ``max - AUTOMATION_DB_POOL_HEAVY_RESERVE_SLOTS``.

Light enqueues defer earlier so heavy phases can still claim reserved slots under load.
"""

from __future__ import annotations

import logging

from api.config.runtime import env_bool, env_float, env_str

logger = logging.getLogger(__name__)

_DEFAULT_HEAVY_EXTRA = frozenset(
    {
        "content_enrichment",
        "unified_intake_extraction",
        "entity_profile_build",
        "storyline_assembly",
        "content_refinement_queue",
    }
)


def pool_lane_scheduling_enabled() -> bool:
    return env_bool("AUTOMATION_DB_POOL_LANE_SCHEDULING", True)


def worker_pool_heavy_reserve_slots(worker_max: int) -> int:
    """Slots reserved for heavy drains (not counted toward light cap)."""
    try:
        reserve = int(env_str("AUTOMATION_DB_POOL_HEAVY_RESERVE_SLOTS", "10"))
    except ValueError:
        reserve = 10
    reserve = max(0, reserve)
    return min(reserve, max(0, worker_max - 2))


def _heavy_phase_names_extra() -> frozenset[str]:
    raw = env_str("AUTOMATION_DB_POOL_HEAVY_PHASES", "").strip()
    if raw:
        return frozenset(x.strip() for x in raw.split(",") if x.strip())
    return _DEFAULT_HEAVY_EXTRA


def phase_is_heavy_drain(phase_name: str) -> bool:
    name = (phase_name or "").strip()
    if not name:
        return False
    if name in _heavy_phase_names_extra():
        return True
    try:
        from api.shared.pipeline_resource_policy import get_phase_policy

        pol = get_phase_policy(name)
        if pol is None:
            return False
        if pol.resource_class in ("gpu_heavy", "db_heavy"):
            return True
        if pol.requires_llm and pol.resource_class != "cpu_light":
            return True
    except Exception as e:
        logger.debug("phase_is_heavy_drain %s: %s", name, e)
    return False


def automation_db_pool_lane_should_defer(
    phase_name: str,
    *,
    worker_max: int,
    in_use: int,
    waiters: int,
    utilization: float,
    pressure: float,
) -> bool:
    """
    Return True to defer *new* scheduled work for ``phase_name`` given worker pool stats.

    Heavy: defer only at exhaustion (full pool or waiters while pool nearly full).
    Light: defer when light lane cap reached (max minus reserve).
    """
    if worker_max <= 0:
        return False

    reserve = worker_pool_heavy_reserve_slots(worker_max)
    light_cap = max(1, worker_max - reserve)

    if waiters > 0 and in_use >= light_cap - 1:
        return True

    if phase_is_heavy_drain(phase_name):
        # Heavy drains may use reserved + light capacity until the pool is full.
        try:
            heavy_thr = float(env_str("AUTOMATION_DB_POOL_HEAVY_UTILIZATION_THRESHOLD", "0.98"))
        except ValueError:
            heavy_thr = 0.98
        return pressure >= heavy_thr or in_use >= worker_max

    try:
        light_thr = float(env_str("AUTOMATION_DB_POOL_LIGHT_UTILIZATION_THRESHOLD", "0.78"))
    except ValueError:
        light_thr = 0.78
    light_pressure = in_use / float(light_cap) if light_cap else pressure
    return in_use >= light_cap or light_pressure >= light_thr or (
        pressure >= light_thr and in_use >= int(light_cap * 0.7)
    )