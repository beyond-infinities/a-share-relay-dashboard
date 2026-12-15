---
name: import-custom-themes
description: >-
  Use when importing curated theme constituent lists (e.g. from Kaipanla
  screenshots or stock lists) into DuckDB CUSTOM_* concepts without overwriting
  existing EM_* F10 tags or duplicating daily bars.
---

# Import Custom Curated Themes (Skeleton)

Apply [the session roles](../../../docs/AI_COLLABORATION.md#roles). Only the authorized sync role may import or rebuild. Read-only requests stop at preview. Route engineering changes through `request sync`.

> Status: Minimal scaffold — expand with OCR/parsing helpers if recurring screenshot imports are automated later.

## Outline

1. **Extract Constituent Tokens**: Parse Chinese stock names or 6-digit codes from user screenshots/text.
2. **Resolve & Persist**: Save via `save_custom_theme(theme_name, tokens)` in `src/history_store.py` (prefix `CUSTOM_*`, preserved across all automatic F10 syncs).
3. **Verify Unmatched Names**: Report any unmatched/delisted/non-A-share tokens back to the user.
4. **Incremental Rebuild**: Run `rebuild_concept_daily(incremental_days=60)` and `build_theme_waves_and_dragons(incremental_days=60)` (or trigger async via `SyncJobManager`) and verify top dragon ranking in Tab 7.
