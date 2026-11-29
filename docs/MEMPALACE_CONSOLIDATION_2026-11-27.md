# MemPalace NI wing consolidation (2026-11-27)

Operator memory cleanup: remove empty legacy agent wings; keep runtime and mined corpora separate.

Vault handoff SSOT: Obsidian `00_Inbox/handoffs/2026-11-27-news-intel-mempalace-consolidation.md`.

## Removed wings

- `wing_news_intelligence`
- `wing_news_intel_fixer`
- `wing_ni-planner`

Verified absent from `mempalace_list_wings` (2026-11-28).

## Preserved wings

| Wing | Role |
|------|------|
| `News Intelligence` | Morning Briefing Manager + decisions (`MEMPALACE_BRIEF_WING` in code) |
| `news_intelligence` | Mined docs / infrastructure corpus |
| `wing_ni-agent` | Agent session diary |

## Still open

1. MCP `mempalace_search` with `wing=News Intelligence` → `Error finding id` (see [`MEMPALACE_NI.md`](MEMPALACE_NI.md)).
2. Stray 1-drawer aliases: `NewsIntelligence`, `News_Intelligence`.
3. `vault_quality_cleanup.py` on Widow when host is online (product vault notes, not MemPalace).

## When Widow is back

```bash
ssh widow
cd /opt/news-intelligence && PYTHONPATH=api .venv/bin/python api/scripts/vault_quality_cleanup.py
```