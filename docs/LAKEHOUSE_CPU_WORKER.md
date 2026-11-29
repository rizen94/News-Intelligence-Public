# CPU offload worker (legacy name: “Lakehouse”)

> **Naming cheat sheet**
>
> | Name on the LAN | IP | Role |
> |-----------------|-----|------|
> | **Lakehouse** (Terra-Master hostname) | `192.168.93.100` | **NAS — storage/backups only** (CIFS, SSH `nas` → port `9222`). No pipeline workers. |
> | **Dockside** | `192.168.93.95` | **Embeddings appliance** (Ollama `nomic-embed-text`) + **recommended CPU offload** for `content_enrichment` / `event_deduplication` (local `:11434` for dedupe). SSH: `petes91`. |
> | **PopOS** | `192.168.93.99` | **GPU generate** (5090): UIE, claims, editorial. |
> | **Widow** | `192.168.93.101` | API, Postgres, scheduler (must not double-drain remote-owned phases). |
>
> This doc’s filename is historical (“Lakehouse”); the **compute target is Dockside**, not the NAS.
>
> **Purpose:** Run **fetch + SQL + embed-dedupe** drains on **Dockside** (`run_lakehouse_cpu_worker.py` or `run_popos_phase_worker.py` with `WORKER_EXECUTION_HOST=dockside`). **PopOS** stays GPU-bound.

**Not for:** `unified_intake_extraction`, research profiling, editorial passes — those stay on PopOS GPU workers.

Related: [WIDOW_DB_ADJACENT_CRON.md](WIDOW_DB_ADJACENT_CRON.md), [PIPELINE_PROCESSING_LANES.md](PIPELINE_PROCESSING_LANES.md), [MONITOR_BLOCKAGES_AND_GPU.md](MONITOR_BLOCKAGES_AND_GPU.md).

---

## Practical first move (recommended)

| Cadence | Host | Command |
|---------|------|---------|
| **Every 15 min** | **Widow** (cron) | `run_widow_db_adjacent.py --context-sync --entity-profile-sync --pending-db-flush` |
| **Embed burn** | **Widow** invokes Dockside Ollama | `scripts/dockside_embed_queue.sh` → `192.168.93.95:11434` (or tunnel `:11435`) |
| **Always-on loop** | **Dockside** | `scripts/run_lakehouse_cpu_worker.py` → `content_enrichment`, `event_deduplication` |

On Dockside use **`OLLAMA_EMBEDDINGS_HOST=http://127.0.0.1:11434`**. From Widow/PopOS use LAN or tunnel. Dedupe is **embed only** — not 5090 generate.

---

## Lakehouse `.env` (example)

```bash
WORKER_EXECUTION_HOST=lakehouse
LAKEHOUSE_CPU_WORKER=true
DB_HOST=192.168.93.101
DB_PORT=6432
DB_PASSWORD=...
DB_POOL_WORKER_MAX=8

WORKER_PHASES=content_enrichment,event_deduplication
EVENT_DEDUPLICATION_BATCH_LIMIT=200

OLLAMA_EMBEDDINGS_HOST=http://192.168.93.95:11434
OLLAMA_DUAL_HOST_ROUTING_ENABLED=false
POPOS_DB_PRESSURE_DEFER_ENABLED=true
```

Deploy the **same git tree** as Widow (`api/config/domains/*.yaml` must match).

---

## Widow `.env` (avoid duplicate drains)

Pick **one** ownership style:

```bash
REMOTE_PHASE_WORKER_OWNED_PHASES=content_enrichment,event_deduplication
```

or:

```bash
AUTOMATION_DISABLED_SCHEDULES=content_enrichment,event_deduplication
```

Still run **context_sync** / **entity_profile_sync** on Lakehouse via `run_widow_db_adjacent.py` and disable those on Widow if desired:

```bash
AUTOMATION_DISABLED_SCHEDULES=content_enrichment,event_deduplication,context_sync,entity_profile_sync,pending_db_flush
```

Restart API after changes: `sudo systemctl restart news-intelligence-api-public`.

---

## Install

### DB-adjacent cron

```bash
sudo cp infrastructure/lakehouse-db-adjacent.cron /etc/cron.d/news-intelligence-lakehouse-db
sudo sed -i 's|/opt/news-intelligence|/path/to/repo|g' /etc/cron.d/news-intelligence-lakehouse-db
sudo chmod 644 /etc/cron.d/news-intelligence-lakehouse-db
```

### CPU worker (systemd user or system unit)

```bash
sudo cp infrastructure/news-intelligence-lakehouse-cpu-worker.service.example \
  /etc/systemd/system/news-intelligence-lakehouse-cpu-worker.service
# Edit WorkingDirectory, User, .env path
sudo systemctl daemon-reload
sudo systemctl enable --now news-intelligence-lakehouse-cpu-worker
```

One-shot test:

```bash
cd /opt/news-intelligence && PYTHONPATH=api .venv/bin/python scripts/run_lakehouse_cpu_worker.py --once
```

---

## Supported phases (`lakehouse_cpu_worker`)

| Phase | Work |
|-------|------|
| `content_enrichment` | Trafilatura / fetch (lane A) |
| `event_deduplication` | DB + embedding similarity (lane D debt) |
| `spine_sql_tail` | SQL tail (optional) |

Context + entity map use **`run_widow_db_adjacent.py`**, not the phase worker.

---

## Monitor

- Phase heartbeats: `scheduler_path=lakehouse_cpu`
- If Widow pool pressure is high, Lakehouse **defers** new drains (`POPOS_DB_PRESSURE_DEFER_ENABLED` / advisory file).

---

## Lane discipline

With `INTAKE_CATCHUP_STRICT=true` on Widow, keep Lakehouse on **enrich + dedupe + db-adjacent**; do not add research/UIE to Lakehouse during spine catch-up.