#!/usr/bin/env python3
"""Print step-by-step capacity ledger math (live DB). Run: PYTHONPATH=api python3 api/scripts/demo_capacity_ledger_math.py"""

from __future__ import annotations

import math
import sys
from datetime import datetime, timezone
from pathlib import Path

_API = Path(__file__).resolve().parent.parent
if str(_API) not in sys.path:
    sys.path.insert(0, str(_API))

_PHASE_RUN_SECONDS = {
    "storyline_assembly": 900,
    "proactive_detection": 600,
    "content_refinement_queue": 420,
}

BUDGET = 14.0


def _fmt_h(n: float | None) -> str:
    if n is None:
        return "—"
    if n >= 100:
        return f"{round(n)}h"
    if n >= 10:
        return f"{n:.0f}h"
    return f"{n:.1f}h"


def main() -> int:
    from services.backlog_metrics import get_all_pending_counts, get_per_run_batch_size_for_phase
    from services.capacity_ledger_service import compute_capacity_ledger

    pending = {k: int(v) for k, v in get_all_pending_counts(refresh_budget_s=45.0).items()}
    ledger = compute_capacity_ledger(pending=pending)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    print("=" * 72)
    print("CAPACITY LEDGER DEMO (live pending + ledger formulas)")
    print(f"Snapshot: {now}")
    print("=" * 72)

    phases = ledger.get("by_phase_backlog") or []
    print("\n--- BACKLOG DRAIN (per phase) ---")
    hdr = f"{'phase':<28} {'pending':>8} {'batch':>6} {'runs':>6} {'sec/run':>8} {'hours':>10}"
    print(hdr)
    print("-" * 72)
    for phase in sorted(phases, key=lambda r: -float(r["drain_hours"])):
        pend = int(phase["pending"])
        batch = int(phase["batch_per_run"])
        runs = int(phase["runs_to_drain"])
        sec = float(phase["est_run_seconds"])
        hrs = float(phase["drain_hours"])
        if hrs <= 0 and pend <= 0:
            continue
        print(f"{phase['phase']:<28} {pend:>8} {batch:>6} {runs:>6} {sec:>8.0f} {hrs:>10.2f}")
        if pend > 0:
            print(
                f"    -> ceil({pend}/{batch}) = {runs} runs; "
                f"{runs} * {sec}s / 3600 = {runs * sec / 3600:.2f} h"
            )

    print("-" * 72)
    sum_h = ledger.get("backlog_drain_hours")
    print(f"{'SUM (ledger model)':<54} {sum_h:>10.2f}")

    print("\n--- INTAKE / DAY ---")
    arts = ledger.get("intake_articles_24h")
    print(f"Articles created (24h): {arts}")
    for row in ledger.get("by_phase_intake") or []:
        dh = row.get("demand_hours_per_day", 0)
        if dh and float(dh) > 0:
            ph = row["phase"]
            units = row["work_units_per_article"]
            daily_u = row["daily_work_units"]
            batch = max(1, get_per_run_batch_size_for_phase(ph))
            sec = _PHASE_RUN_SECONDS.get(ph, 300)
            print(f"  {ph}: {arts} articles * {units} units = {daily_u} units/day")
            print(f"    -> ({daily_u}/{batch}) runs * {sec}s = {dh} h/day")

    intake = ledger.get("intake_demand_hours_per_day")
    budget = ledger.get("budget_gpu_hours_per_day")
    print(f"\nIntake demand total: {intake} h/day")
    print(f"Budget (CAPACITY_GPU_HOURS_PER_DAY): {budget} h/day")
    print(f"backlog / budget = {ledger.get('backlog_vs_budget_ratio')}x")
    print(f"intake / budget = {ledger.get('intake_vs_budget_ratio')}x")
    uw = ledger.get("underwater")
    print(
        f"underwater = {uw}  "
        f"(intake > {budget} OR drain > {2 * BUDGET})"
    )

    print("\n" + "=" * 72)
    print("STORYLINE_ASSEMBLY — ledger vs domain-pass model")
    print("=" * 72)
    pend_sa = int(pending.get("storyline_assembly", 0))
    batch_sa = max(1, get_per_run_batch_size_for_phase("storyline_assembly"))
    sec_sa = _PHASE_RUN_SECONDS["storyline_assembly"]
    runs_naive = math.ceil(pend_sa / batch_sa) if pend_sa else 0
    hrs_naive = runs_naive * sec_sa / 3600

    try:
        from services.storyline_assembly_service import count_unlinked_articles, domains_needing_assembly

        domains = domains_needing_assembly()
        domain_rows = [(dk, count_unlinked_articles(dk)) for dk in domains]
    except Exception as e:
        domains = []
        domain_rows = []
        print(f"(domain fetch failed: {e})")

    print(f"\nPending (unlinked articles, summed): {pend_sa}")
    print(f"Ledger batch_per_run: {batch_sa}")

    print("\n[A] LEDGER (treats each article as one run):")
    print(f"    runs = ceil({pend_sa} / {batch_sa}) = {runs_naive}")
    print(f"    hours = {runs_naive} * {sec_sa}s / 3600 = {hrs_naive:.2f} h")

    print("\n[B] DOMAIN-PASS (one automation tick often = one domain cycle):")
    print(f"    domains above threshold: {len(domains)}")
    for dk, n in sorted(domain_rows, key=lambda x: -x[1]):
        print(f"      {dk}: {n} unlinked")
    domain_runs = len(domains)
    hrs_domain_wave = domain_runs * sec_sa / 3600
    print(f"    One full wave: {domain_runs} domains * {sec_sa}s = {hrs_domain_wave:.2f} h")

    print("\n--- CHIP LABEL (Monitor Pulse) ---")
    label = (
        f"drain {_fmt_h(sum_h)} · intake/d {_fmt_h(intake)} · "
        f"budget {_fmt_h(budget)} · {'underwater' if uw else 'in budget'}"
    )
    print(f"  {label}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())