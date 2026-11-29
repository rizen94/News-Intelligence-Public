"""Static backlog ↔ selection contracts (no DB)."""

from shared.backlog_selection_contracts import (
    BACKLOG_SELECTION_CONTRACTS,
    assert_backlog_contracts,
    contract_catalog,
)


def test_backlog_selection_contracts_pass():
    failures = assert_backlog_contracts()
    assert failures == [], failures


def test_contract_catalog_covers_core_phases():
    phases = {c["phase"] for c in contract_catalog()}
    assert "entity_profile_build" in phases
    assert "claim_extraction" in phases
    assert "entity_extraction" in phases
    assert "event_extraction" in phases
    assert "storyline_discovery" in phases
    assert "proactive_detection" in phases
    assert "storyline_assembly" in phases
    assert "content_refinement_queue" in phases
    assert "story_continuation" in phases
    assert len(BACKLOG_SELECTION_CONTRACTS) >= 9


def test_capacity_ledger_shape_without_db_pending():
    from services.capacity_ledger_service import compute_capacity_ledger

    ledger = compute_capacity_ledger(
        pending={
            "entity_profile_build": 100,
            "claim_extraction": 0,
            "content_refinement_queue": 8,
        }
    )
    assert ledger["budget_gpu_hours_per_day"] > 0
    assert "backlog_drain_hours" in ledger
    assert "intake_demand_hours_per_day" in ledger
    assert isinstance(ledger["by_phase_backlog"], list)
    assert ledger["backlog_drain_hours"] >= 0


def test_capacity_ledger_aligns_with_phase_dashboard_runs():
    from services.capacity_ledger_service import compute_capacity_ledger

    dashboard = [
        {
            "phase_name": "metadata_enrichment",
            "pending_records": 270,
            "estimated_batch_per_run": 15,
            "batches_to_drain": 18,
            "avg_duration_sec_24h": None,
        },
        {
            "phase_name": "storyline_assembly",
            "pending_records": 90,
            "estimated_batch_per_run": 1,
            "batches_to_drain": 90,
            "avg_duration_sec_24h": 900.0,
        },
    ]
    ledger = compute_capacity_ledger(pending={}, phase_dashboard=dashboard)
    assert ledger["drain_scope"] == "phase_dashboard"
    assert ledger["table_runs_to_drain_total"] == 108
    # 18 * 180s + 90 * 900s
    expected = (18 * 180.0 + 90 * 900.0) / 3600.0
    assert abs(float(ledger["backlog_drain_hours"]) - expected) < 0.02
