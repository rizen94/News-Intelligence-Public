# Widow: remote phase ownership + pool ops (2026-11)

Quick reference for **where work runs** and **why Monitor “Runs 24h” can be 0** while backlog is high.

---

## Remote ownership (Widow `.env`)

```bash
REMOTE_PHASE_WORKER_OWNED_PHASES=unified_intake_extraction,content_enrichment,event_deduplication
```

When a phase is listed here, **Widow AutomationManager does not drain it** — history rows appear on the **worker host** (Dockside/PopOS), not in Widow `automation_run_history`.

| Phase | Typical owner | Widow Monitor runs |
|-------|----------------|-------------------|
| `unified_intake_extraction` | PopOS phase worker | 0 (expected) |
| `content_enrichment` | Dockside `run_lakehouse_cpu_worker.py` | 0 (expected) |
| `event_deduplication` | Dockside (same worker) | 0 (expected) |
| `content_refinement_queue` | PopOS GPU worker (add to `WORKER_PHASES` + optional remote own) | Widow unless remote-listed |
| `entity_profile_sync` | Widow cron **or** AutomationManager (not both) | cron log / AM |

**Refinement on PopOS:** add `content_refinement_queue` to PopOS `WORKER_PHASES` and optionally to `REMOTE_PHASE_WORKER_OWNED_PHASES` on Widow so scheduling is not duplicated.

See [LAKEHOUSE_CPU_WORKER.md](LAKEHOUSE_CPU_WORKER.md), [PIPELINE_OPERATIONS_WIDOW.md](PIPELINE_OPERATIONS_WIDOW.md).

---

## DB-adjacent cron (entity_profile_sync)

Install: `infrastructure/widow-db-adjacent.cron` → `/etc/cron.d/news-intelligence-widow-db`

**Requires** `PYTHONPATH=/opt/news-intelligence` (not `PYTHONPATH=api` — breaks `from api.shared...`).

On the API host:

```bash
AUTOMATION_DISABLED_SCHEDULES=context_sync,entity_profile_sync,pending_db_flush
```

So cron owns those phases; API does not double-run.

**Verify:**

```bash
tail -20 /opt/news-intelligence/logs/widow_db_adjacent.log
# Should show entity_profile_sync / context_sync lines — not ModuleNotFoundError: api
```

---

## Connection-hold audit (worker pool at 98%)

| Area | Pattern | Risk |
|------|---------|------|
| `article_content_enrichment_service` | Phase 1 claim → **close conn** → HTTP fetch → phase 3 write | Low (good) |
| `claim_extraction_service` | IDs from SQL, then `extract_claims_*` without held conn | Low (good) |
| `content_refinement_queue_service` | `_run_timeline_narrative` now releases conn before bundle + narrative LLM; `_run_headline_refiner` already did | Low after fix |
| `backlog_metrics` COUNT storm | UI pool + single-flight refresh (default) | Mitigated in code |

**Rule:** read → `conn.close()` → LLM/HTTP → short write transaction.

---

## Pool headroom (no size increase)

See [RESOURCE_BUDGETS_AND_LEAN_PIPELINE.md](RESOURCE_BUDGETS_AND_LEAN_PIPELINE.md): UI pool for pages + backlog COUNTs, worker lanes (heavy reserve), `AUTOMATION_MAX_CONCURRENT_TASKS=6`, `BACKLOG_CACHE_TTL_SECONDS=120`.