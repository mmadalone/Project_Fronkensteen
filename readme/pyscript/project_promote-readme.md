# Project Promotion Engine

Reads `/config/projects/*.md` files with YAML frontmatter, filters by status (active/blocked), and promotes project data to L2 memory keys and L1 sensors (`state.set()`) for hot context injection. Tracks each project's status between syncs and fires `ai_project_status_changed` when one changes. Supports optional LLM-generated summaries cached by body hash. Part of the Project Awareness for Voice Agents feature.

## Services

| Service | Parameters | Returns | Description |
|---------|-----------|---------|-------------|
| `pyscript.project_promote_now` | `force` (bool, default false) | `{status, op, total_files, total_parsed, promotable, l2_ok, l2_fail, llm_summaries, hot_line, summary, scan_failed, stale, test_mode, status_changes, elapsed_ms}`; skipped calls return `{status, op, skipped, reason}` with `reason` = `cache_valid`, `disabled` or `in_flight` | Promote project data from markdown files to L2 memory and the L1 sensors, and fire status-change events. Use `force=true` to bypass the cache, the kill switch and the in-flight skip. |

The service uses `supports_response="optional"`: automations can read the result with `response_variable`, and dashboard buttons can call it without asking for one (the AI dashboard's **Promote Now** button does).

## Triggers

| Trigger | Function | Condition |
|---------|----------|-----------|
| `@time_trigger("startup")` | `project_promote_startup` | Initialize the status sensor and run an initial promotion with `force=true`. Also runs after every reload of the module. |
| `@time_trigger("cron(*/30 * * * *)")` | `project_promote_periodic` | Periodic sync every 30 minutes (respects the cache and the in-flight skip). |

## Key Functions

- `_parse_frontmatter(content)` -- Parse YAML frontmatter from markdown. Simple key:value parsing, no external YAML lib. `@pyscript_compile`.
- `_slug_from_filename(filename)` -- Derive slug from filename (strip .md, lowercase). `@pyscript_compile`.
- `_format_l2_value(meta, body, summary_text)` -- Format project data for L2 storage with pipe-delimited fields. `@pyscript_compile`.
- `_format_hot_context_entry(meta, summary_text)` -- Format single project for hot context line. `@pyscript_compile`.
- `_build_hot_context_line(projects, limit)` -- Build hot context line from sorted projects. Full text stored in `full_text` attribute (state truncated to 255 chars by HA). `@pyscript_compile`.
- `_build_summary_line(projects)` -- Build active/blocked counts + high-priority names. Full text in `full_text` attribute. `@pyscript_compile`.
- `_diff_statuses(previous, current, names, carry)` -- Compare last-seen statuses with this scan; returns `(changes, new_state)`. `@pyscript_compile`.
- `_scan_project_files(directory)` -- Scan directory for .md files; also returns the files that could not be read. `@pyscript_executor`.
- `_read_status_state(path)` / `_write_status_state(path, statuses, saved_at)` -- Load and atomically save the last-seen statuses (unique temp file + fsync + `os.replace`); neither raises. `@pyscript_executor`.
- `_simple_hash(text)` -- Simple hash for change detection (no crypto needed). `@pyscript_compile`.
- `_generate_llm_summary(slug, body)` -- LLM-generated 1-2 sentence summary, cached by body hash.
- `_ensure_status_loaded()` / `_persist_status_state()` -- Lazy load of the saved statuses; one writer at a time, retried on the next sync after a failed write.
- `_promote_internal(test_mode, force)` -- Core promotion logic: scan, parse, filter, status diff + events, write L2 + L1.

## State Dependencies

- `input_boolean.ai_project_tracking_enabled` -- Kill switch (off = skip unless forced)
- `input_boolean.ai_test_mode` -- Test mode (log what would happen, no writes, no status events)
- `input_number.ai_project_hot_context_limit` -- Max projects in hot context line (default 5)
- `sensor.ai_project_hot_context_line` -- Output: top priorities for hot context. `full_text` attribute has untruncated content.
- `sensor.ai_active_projects_summary` -- Output: counts + high-priority names. `full_text` attribute has untruncated content.
- `sensor.ai_project_data_stale` -- Output: `on` after a failed folder scan, `off` after a successful sync
- `sensor.ai_project_last_sync` -- Output: last sync timestamp
- `sensor.ai_project_promotion_status` -- Output: last result (`idle`, `ok`, or `test` in test mode); attributes carry the result dict, including `status_changes`
- `/config/pyscript/project_status_state.json` -- Runtime state: last-seen status per project (not shipped)

## Events

| Event | Data | When |
|-------|------|------|
| `ai_project_status_changed` | `slug`, `name`, `old_status`, `new_status` | A project's frontmatter `status` differs from the last applied sync. |

## Package Pairing

Pairs with `packages/ai_project_tracking.yaml` (documentation of the sensors, helpers and event). Helpers: `input_boolean.ai_project_tracking_enabled`, `input_button.ai_project_sync_now` (used by the `project_sync` blueprint) and `input_number.ai_project_hot_context_limit`.

## Called By

- **Blueprints**: `project_sync.yaml` calls `project_promote_now` on its schedule, on the Sync Now button (forced) and at startup, and turns `ai_project_status_changed` into notifications
- **Dashboard**: the AI dashboard's **Promote Now** button calls `project_promote_now` with `force: true`
- **Hot context**: `packages/ai_context_hot.yaml` reads `ai_project_hot_context_line` `full_text` attribute for agent injection
- **Briefing**: `proactive_briefing.py` reads `full_text` attribute via `_section_projects()` for briefing assembly
- **Depends on**: `pyscript/memory.py` (L2), `pyscript/common_utilities.py` (llm_task_call for summaries)

## Notes

- **Source of truth**: Markdown files in `/config/projects/*.md` with YAML frontmatter (`name`, `status`, `priority`, `category`, `next_action`, `due_date`, `auto_summary`, `summary`). The parser is not YAML: one `key: value` per line, no multi-line values. Without `name`, the first `# ` heading of the body is used, else the filename.
- **Promotable statuses**: Only `active` and `blocked` projects are promoted. Paused/done/archived are skipped, so voice agents can't report on them at all.
- **What the agents see**: the hot context line (`Name (status — next_action)` for the top projects) and, through L2 memory, the summary, next action and the first 500 characters of the body.
- **Promote cache**: 5-minute TTL debounces rapid triggers. Bypassed with `force=true`.
- **In-flight skip**: a non-forced call while a promotion runs returns `reason: in_flight` (the 30-minute cron and the `project_sync` schedule often fire in the same second).
- **Status tracking**:
  - Every sync compares each project's `status` with the last applied sync and fires `ai_project_status_changed` per change.
  - The first sync without a saved state only records a baseline. New, deleted and renamed project files fire nothing.
  - A file whose frontmatter didn't parse (for example caught half-saved), a file that couldn't be read, or two files with the same slug keep their previous status instead of producing a false change.
  - An empty folder keeps the saved state.
  - Overlapping syncs can't fire the same change twice, and an older sync finishing late is ignored.
  - Forced syncs track changes even while the kill switch is off. Test mode only logs what would fire.
- **LLM summaries**: When `auto_summary: true` in frontmatter, calls `pyscript.llm_task_call` with the household task instance (`input_text.ai_task_instance`, else the install's ha_text_ai sensor) to generate a summary. Cached by body hash to avoid re-summarizing unchanged content. If no LLM summary comes back, the frontmatter `summary` is used.
- **Failure handling**: Consecutive scan failures increment a counter. After 3 failures, creates a persistent notification. Counter resets on success and dismisses the notification.
- **L2 schema**: key=`project:{slug}` (stored by `memory.py` as `project_{slug}`), tags=`project {category} {status} {priority}`, scope=user, expiry=7d.
- **Priority sort**: high=0, medium=1, low=2. Hot context line shows highest priority first.
