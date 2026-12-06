# AI Project Tracking

Documents the entities of the project awareness system, which lets voice agents reference active projects in hot context and briefings. The source of truth is markdown files with YAML frontmatter in `/config/projects/`. The pyscript engine reads those files, promotes project data to L2 memory and L1 sensors, and fires an event when a project's status changes.

## What's Inside

| Type | Count |
|------|-------|
| Input helpers (external) | 3 |
| Pyscript sensors (dynamic) | 5 |
| Events | 1 |

## Entity Reference

| Entity ID | Type | Purpose |
|-----------|------|---------|
| `input_boolean.ai_project_tracking_enabled` | Input Boolean | Kill switch (on by default; forced syncs run anyway) |
| `input_button.ai_project_sync_now` | Input Button | Sync now: the `project_sync` blueprint's manual trigger (forced sync) |
| `input_number.ai_project_hot_context_limit` | Input Number | Max number of projects shown in hot context (default 5) |
| `sensor.ai_project_hot_context_line` | Pyscript sensor | Top priorities for hot context. `full_text` attribute has untruncated content |
| `sensor.ai_active_projects_summary` | Pyscript sensor | Active/blocked counts + high-priority names, used by the briefing. `full_text` attribute has untruncated content |
| `sensor.ai_project_data_stale` | Pyscript sensor | `on` after a failed folder scan, `off` after a successful sync |
| `sensor.ai_project_last_sync` | Pyscript sensor | Timestamp of the last sync |
| `sensor.ai_project_promotion_status` | Pyscript sensor | Last sync result (`idle`, `ok`, or `test` in test mode); attributes carry the counts, the hot line and `status_changes` |

All pyscript sensors are set by `pyscript/project_promote.py` via `state.set()`; they are runtime values, not helpers.

## Events

| Event | Data | When |
|-------|------|------|
| `ai_project_status_changed` | `slug`, `name`, `old_status`, `new_status` | A project's `status` changed since the last sync. The `project_sync` blueprint can turn it into a notification. |

## Dependencies

- **Pyscript:** `pyscript/project_promote.py` — reads project files, promotes to L2 + L1 sensors, fires the status event
- **Blueprint:** `project_sync.yaml` — schedule, Sync Now button, stale and status-change notifications
- **Source files:** `/config/projects/*.md` — markdown with YAML frontmatter (see Notes)
- **Pyscript:** `pyscript/memory.py` — L2 memory (key=`project:{slug}`, stored as `project_{slug}`; tags=`project {category} {status} {priority}`)
- **Helper files:** `helpers_input_boolean.yaml` (kill switch), `helpers_input_button.yaml` (sync now), `packages/ai_dev_helpers.yaml` (hot context limit)
- **Runtime state:** `/config/pyscript/project_status_state.json` — last-seen status per project (created by the engine, not shipped)

## Cross-References

- **ai_context_hot.yaml** — projects block injected after Schedule section using `ai_project_hot_context_line` `full_text` attribute
- **pyscript/proactive_briefing.py** — `_section_projects()` includes active projects in briefing content
- **proactive_briefing.yaml** blueprint — `projects` available as a briefing section
- **ai-dashboard.yaml** — Project Tracking card with a **Promote Now** button

## Notes

- Frontmatter fields: `name` (else the first `# ` heading, else the filename), `status` (active/paused/blocked/done/archived), `priority` (high/medium/low), `category` (free-form word, used as an L2 tag), `next_action`, `due_date`, `auto_summary`, `summary`. One `key: value` per line; the parser is not YAML.
- Only `active` and `blocked` projects reach the voice agents; paused, done and archived files are skipped entirely.
- The agents see the hot context line (`Name (status — next_action)`) and, through L2 memory, the summary, next action and the first 500 characters of the body.
- When `auto_summary: true` is set in frontmatter, the engine calls `llm_task_call` to generate a summary, cached by body hash.
- L2 entries use scope=user, expiry=7d.
