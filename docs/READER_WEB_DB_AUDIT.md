# Reader web → API → database audit (2026-11)

## Pages and call paths

| Reader route | Client | API | Primary DB reads |
|--------------|--------|-----|------------------|
| `/`, `/news` | `usePagedFeed('news')` | `GET /api/reader/home?domain&section=news` | `{schema}.storylines`, `storyline_articles`, vault morning expansions |
| `/current` | `usePagedFeed('current_events')` | `…section=current_events` | Same candidates + `intelligence.tracked_events` (batch match), vault priority arcs |
| `/one-offs` | `usePagedFeed('one_offs')` | `…section=one_offs` | Storylines + research units |
| `/research` | `usePagedFeed('research')` | `…section=research` | Research subject tables |
| `/hubs` | `fetchSituations` | `GET /api/reader/situations?domain` | `intelligence.tracked_events`, `intelligence.narrative_threads`, vault hubs |
| `/storylines/:domain/:id` | `fetchStoryline` | `GET /api/reader/storylines/{id}?domain` | `{schema}.storylines`, articles, enrichment |
| `/{domain}/articles/:id` | `fetchArticleIntelligence` | `GET /api/reader/articles/{id}/intelligence` | `{schema}.articles` |

Domain scoping: `?domain=` → `_resolve_domain_pairs()` limits which **schemas** are queried. Default when param omitted = **politics** (`useV2Domain`).

## Problem 1 — Politics current shows AI (fixed)

**Symptom:** Long-running arcs on `/current?domain=politics` showed AI (or other silo) headlines.

**Root cause:** `_inject_morning_ongoing_into_current()` prepended **global** vault catalog from `_priority_current_event_units()` / `_morning_expansion_units()` with **no `domain` filter**, after politics-only SQL classification.

**Fix:** Pass `domain_filter=domain` into vault injectors; filter units by `unit["domain"]`.

**Related:** Situations tracked list used `WHERE domain = ANY(domain_keys)` on rows tagged with **all silos**; links used `storyline_id` domain (e.g. AI) while card appeared under politics.

**Fix:** `_tracked_event_belongs_to_domain()` — primary domain from `storyline_id` prefix wins; multi-silo tag soup hidden from domain-specific index.

**Related:** `_batch_open_tracked()` treated any `domain_keys` overlap as a hit. **Fix:** explicit `storyline_id` domain:id match; for 5+ domain keys require storyline mention in prose.

## Problem 2 — Per-page accuracy checklist

| Section | Accurate when | Known gaps |
|---------|---------------|------------|
| News | Storylines in selected schema with material update + dek | Vault catalog inject now domain-scoped; cache TTL 60s may lag |
| Current | Politics schema + tracked match + vault ongoing | Tracked match now stricter; empty if no politics vault arcs |
| One-offs / Research | Domain-scoped pairs in `build_reader_home` | Research cross-links need `domain` on each unit |
| Situations | Tracked + narratives for domain | Supersets with wrong `storyline_id` still need pipeline fix (data) |
| Storyline reader | `domain` param matches schema | Merged storyline redirects via lineage |

## Verify after deploy

```bash
# Politics current — all items domain politics
curl -sS 'https://news-intelligence-ag.duckdns.org/api/reader/home?domain=politics&section=current_events&page_size=20' \
  | jq '[.current_events[] | .domain] | unique'

# Situations — Healey superset (3266) should not appear under politics when storyline is AI
curl -sS 'https://news-intelligence-ag.duckdns.org/api/reader/situations?domain=politics' \
  | jq '.tracked_events[] | select(.id==3266)'
```

## Data hygiene (follow-up)

- Repair `intelligence.tracked_events.domain_keys` on consolidation rows (avoid 9-silo arrays).
- Align `storyline_id` on superset events with primary child domain (e.g. `politics:3845`).