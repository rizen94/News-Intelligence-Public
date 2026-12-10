# NI accuracy bootstrap (always-on)

**Binding:** At **task start**, before the first `postgres-mcp__*` SQL or `vault_write_*`, call:

`obsidian-vault__vault_read_note` → `relative_path`: **`40_Reference/agent-accuracy-pack.md`**

Skip only if you already read that note **in this same Cline task** (after a compact, read it again).

**Workspace:** open **`news_intelligence`** only — not `News Intelligence/`.

**Retrieval:** prefer **`unified-search__unified_search`** for stack + vault facts; use `search_codebase` / repomix for symbols.

**SQL:** `list_schemas` → `public.domains` → `get_object_details` → `execute_sql` with `LIMIT`; never `public.articles`, `items`, or `nri.*`.

Full pack + templates: vault `40_Reference/agent-accuracy-pack.md`, `40_Reference/cline-handoff-template.md`.