# AI Project Sync

![AI Project Sync](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/project_sync-header.jpeg)

Keeps the voice agents' project awareness fresh. A thin wrapper around `pyscript/project_promote.py`: it asks the engine to read `/config/projects/*.md` into L2 memory and the hot-context sensors on a schedule, at startup and when you press **Sync Now**. It posts a notification when a sync fails, clears it once syncing works again, and can tell you when a project's status changes.

## How It Works

```
┌──────────────────────────────────────────────┐
│ Triggers (any of):                           │
│  • Every N minutes (/5 … /30)                │
│  • Sync Now button pressed                   │
│    (or an on/off helper turning on)          │
│  • Home Assistant started                    │
│  • ai_project_status_changed event           │
└──────────────────────┬───────────────────────┘
                       ▼
┌──────────────────────────────────────────────┐
│ Condition: enabled · an on/off helper only   │
│ counts when it turns on · status events only │
│ when status notifications are on             │
└──────────────────────┬───────────────────────┘
                       ▼
          status event? ── yes ──► Notification
                       │           "<name>: <old> → <new>"
                       │ no        (one per project)
                       ▼
┌──────────────────────────────────────────────┐
│ 0. Startup only: wait for pyscript (≤ 3 min) │
│ 1. pyscript.project_promote_now              │
│    (force = true for the manual trigger)     │
│ 2. Turn an on/off helper back off            │
│ 3. Folder unreadable (stale)? → notification │
│ 4. Clean sync? → clear that notification     │
└──────────────────────────────────────────────┘
```

## Key Design Decisions

### The engine schedules itself too
`project_promote.py` already syncs at startup and every 30 minutes on its own. This blueprint adds a schedule you can see and change, the Sync Now button and the notifications. The engine skips a scheduled call that arrives while another sync is running (`in_flight`) or within 5 minutes of the last one (`cache_valid`), so overlapping schedules cost nothing.

### `/N` minutes, from a dropdown
A time pattern needs `/30` for "every 30 minutes"; a bare `30` means "at :30 past each hour", which was v1's bug. The dropdown offers the even steps that divide an hour. The input got a new name in v2 (`sync_interval`), so a value stored by v1 can't bring the bug back; Home Assistant ignores the leftover key.

### Queued runs
The engine fires `ai_project_status_changed` while this automation's own sync call is still running. In `single` mode that event would be dropped, so v2 queues runs, up to 25 so a sync with many status changes can't lose notifications. Every filter lives in the top-level condition, so filtered runs never take a queue slot.

### A button for manual sync
v1 defaulted to an on/off helper that no longer existed, so manual sync never fired. v2 ships `input_button.ai_project_sync_now`. A never-pressed button reads `unknown`, so the trigger only ignores changes *from* `unavailable` (a helper coming back after a reload): the first press still counts. An on/off helper picked before v2 keeps working and is turned back off after the sync.

### The folder is fixed
The engine always reads `/config/projects`, including its own startup and 30-minute syncs. A folder setting on the automation could only make syncs disagree, so v2 removed the old "Project directory" input, which never did anything.

## Features

- **Scheduled sync** — every 5, 10, 15, 20 or 30 minutes.
- **Sync Now** — press `input_button.ai_project_sync_now` for an immediate, forced sync. It skips the engine's 5-minute cache and runs even when project tracking is switched off.
- **Startup sync** — after Home Assistant starts, once pyscript is ready.
- **Stale notification** — when the project folder can't be read, with the consecutive-failure count; cleared automatically after the next clean sync.
- **Status-change notifications** (optional) — for example "UC Remote 3: active → blocked", one notification per project.

## Prerequisites

- Home Assistant 2024.10.0 or newer.
- Project Fronkensteen's **creative** feature group: `pyscript/project_promote.py` (provides `pyscript.project_promote_now` and the `ai_project_status_changed` event) and `packages/ai_project_tracking.yaml`.
- `input_button.ai_project_sync_now`, shipped in `helpers_input_button.yaml`.
- Project files in `/config/projects/*.md` with frontmatter (see the [engine README](../pyscript/project_promote-readme.md)).

## Installation

1. Copy `project_sync.yaml` to `config/blueprints/automation/madalone/`. The Project Fronkensteen installer does this when the creative group is selected.
2. Create an automation: **Settings → Automations & scenes → Create automation → Use blueprint**.

## Configuration

### ① Core

| Input | Default | Description |
|-------|---------|-------------|
| **Enable** | `true` | Kill switch for this automation instance. |
| **Sync interval** | Every 30 minutes (`/30`) | How often to ask the engine to sync: `/5`, `/10`, `/15`, `/20` or `/30`. The engine also syncs every 30 minutes on its own, so only shorter intervals add anything. |
| **Manual trigger** | `input_button.ai_project_sync_now` | Press to sync now (forced). An on/off helper also works: switch it on, and it turns itself back off after the sync. |

### ② Notifications

| Input | Default | Description |
|-------|---------|-------------|
| **Notify on stale** | `true` | Persistent notification `ai_project_sync_stale` when a sync can't read the project folder; cleared after the next clean sync. |
| **Notify on status change** | `false` | Persistent notification `ai_project_status_<slug>` when a project's status changes between syncs. New, deleted and renamed project files aren't reported. |

## Technical Notes

- `mode: queued`, `max: 25`, `max_exceeded: warning`.
- `force` is `true` only for the manual trigger. It bypasses the engine's 5-minute cache and its kill switch (`input_boolean.ai_project_tracking_enabled`).
- The sync call uses `continue_on_error: true`, so the on/off-helper reset still runs if the call fails. A failed call still shows in the trace and leaves any stale notification in place.
- The result is read as scalars (`r_ok`, `r_stale`, `r_clean`), never as a whole dict, and every read is guarded, so a missing or skipped response can't break the run.
- The stale notification is cleared only after a sync that ran (not skipped), wasn't stale and wasn't in test mode.
- Status changes come from the engine: it remembers each project's last status in `/config/pyscript/project_status_state.json` and fires `ai_project_status_changed` (`slug`, `name`, `old_status`, `new_status`). Forced syncs track changes even while project tracking is switched off.
- Startup runs wait up to 3 minutes for `sensor.ai_last_satellite` (seeded by `state_bridge.py`) as a pyscript-ready signal.

## Changelog

- **v2 (2026-12-06):** Fixed the schedule (`/N`; v1's `30` fired once an hour at :30). A new Sync Now button replaces the default `input_boolean.ai_project_data_stale`, which had been removed. Status-change notifications now work (engine event + queued runs). The stale notification is cleared after a clean sync. Removed the "Project directory" input, which never did anything. Header image and changelog added to the description.
- **v1:** Initial blueprint.

## Author

**madalone**

## License

See repository for license details.
