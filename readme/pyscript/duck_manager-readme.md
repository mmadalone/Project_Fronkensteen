# Duck Manager — Unified Volume Ducking Engine

Reference-counted session-based volume ducking for media players. The first session captures current volumes and ducks; the last session ending restores. Multiple sources (satellite wake, TTS queue, external callers) can overlap safely without race conditions. Includes crash recovery via JSON snapshot file and a watchdog that force-restores stale sessions.

## Services

| Service | Parameters | Returns | Description |
|---------|-----------|---------|-------------|
| `pyscript.duck_manager_duck` | `source` (default "external"), `detail` | `{status, op, session_id}` | Start a ducking session. Captures and ducks on the first session. Returns a session_id for later restore. `supports_response="only"` |
| `pyscript.duck_manager_restore` | `session_id`, `wait_for_playback` (default true) | `{status, op, restored, remaining_sessions}` | End a ducking session. With `wait_for_playback`, waits for the announcement players to finish, then restores volumes when the last session ends. The TTS queue passes `false`: it waits for its own speech first (since 2026-12-20). `supports_response="only"` |
| `pyscript.duck_manager_force_restore` | _(none)_ | `{status, op}` | Emergency: clear all sessions and restore volumes immediately. Used for recovery from stuck ducking state. `supports_response="optional"` |
| `pyscript.duck_manager_status` | `notify` (default false) | `{status, op, active_sessions, sessions, snapshot_entries, snapshot, ducking_flag, last_duck_event}` | Debug: returns all active sessions, volume snapshot, and flag state. With `notify: true`, also posts the report as a persistent notification (the dashboard button sets it). `supports_response="optional"` |
| `pyscript.duck_manager_mark_user_adjusted` | `entity_id`, `detected` (bool, default false) | `{status, op, entity_id, reason?}` | I-22: Mark a media player as user-adjusted during ducking. On restore, its volume will not be reset to the pre-duck level. With `detected: true` (the caller only saw the volume change, like Volume Sync) a volume that the duck manager set itself is ignored (`reason: own_change`). `supports_response="only"` |
| `pyscript.duck_manager_update_snapshot` | `entity_id`, `volume_level`, `detected` (bool, default false: the volume was read from the speaker, not chosen; the duck manager's own volumes are then ignored) | `{status, op, entity_id, old_volume, new_volume}` | Duck guard: update the snapshot for a media player so restore uses the new volume instead of the stale pre-duck level. Called by blueprints after `volume_set` during active ducking. Returns `noop` if not ducking or entity not in snapshot. `supports_response="only"` |

## Triggers

| Trigger | Function | Condition |
|---------|----------|-----------|
| `@state_trigger(assist_satellite entities)` | `_on_satellite_change` | Ducks when any configured satellite leaves idle state, restores when all satellites return to idle. 2-second debounce on restore. |
| `@time_trigger("cron(* * * * *)")` | `_duck_watchdog` | Every-minute watchdog: checks for stale sessions exceeding timeout and force-restores. Creates persistent notification on watchdog trigger. |
| `@time_trigger("startup")` | `_duck_manager_startup` | Crash recovery from snapshot file, clears stale state, initializes helper defaults |

## Key Functions

- `_capture_and_duck()` — Two-pass volume capture: Pass 1 reads volumes (with I-24 alias resolution — prefers MA entity volume over native for same-device entities), Pass 2 uses buddy fallback or default volume for devices that failed to report. Then sets duck/announcement volumes.
- `_original_volume()` / `_is_ours()` — What was the volume really? The module remembers the last volumes it sent to each speaker and the one it put back. Only a speaker that still shows a volume from the last ducking (a late report, or nothing reported since) gets the remembered one; otherwise the real volume counts, however low. Speakers quieter than the duck level are left alone.
- `_restore_and_verify()` — Two-pass restore: Pass 1 re-reads alias/entity volume before restoring — if something changed it during the duck session, restores to the current value instead of the stale snapshot. Pass 2 verifies and retries any that didn't stick. Skips user-adjusted entities (I-22).
- `_wait_for_announcements_done()` — Dynamic or fixed-delay wait for TTS playback to finish before restoring. Dynamic mode polls announcement player states with 250ms intervals.
- `_build_volume_alias_map()` — I-24: Scans entity registry to auto-discover Music Assistant entities that wrap duck group / announcement members (same physical device, different HA integration). Two matching patterns: (A) shared `unique_id` across platforms (Sonos ↔ MA), (B) MA `unique_id` equals the native entity's `entity_id` (ESPHome/SpotifyPlus HA Player Provider). Cached at startup.
- `_get_volume_buddies()` — Derives buddy map from volume_sync group helpers. Alexa devices (unreliable volume reporters) use their buddy's volume as fallback.
- `_save_snapshot()` / `_load_snapshot()` — JSON file persistence for crash recovery

## State Dependencies

- `input_boolean.ai_duck_manager_enabled` — Kill switch
- `sensor.ai_ducking_flag` — Set ON during active ducking, used by volume_sync to skip synchronization
- `entity_config.yaml` `duck.group` — List of media players to duck (moved from `input_text` in Phase 2)
- `entity_config.yaml` `duck.announcement_players` — List of players to boost for TTS (moved from `input_text` in Phase 2)
- `entity_config.yaml` `duck.satellites` — List of satellites that trigger ducking (moved from `input_text` in Phase 2)
- `input_number.ai_duck_volume` — Volume level during ducking (0.0-1.0)
- `input_number.ai_duck_announce_volume` — Volume level for announcement players
- `input_number.ai_duck_watchdog_timeout` — Seconds before watchdog force-restores (default: 120)
- `input_select.ai_tts_restore_mode` — Restore timing: `fixed` or `dynamic`
- `input_number.ai_duck_restore_delay` / `ai_duck_restore_timeout` / `ai_duck_post_buffer` — Restore timing parameters
- These four apply when `wait_for_playback` is on: after a conversation with a voice satellite, and for outside callers. `_wait_for_announcements_done()` only watches `duck.announcement_players`, and it looks once at the start: a speaker that hasn't reported `playing` yet counts as finished, and the post buffer follows. That's why the TTS queue no longer relies on it (2026-12-20: Kodi came back 2.5 s before the end of an answer).
- `input_select.ai_duck_behavior` — I-39: `volume`, `pause`, or `both`
- `input_number.ai_duck_pre_delay_ms` — I-21: Pre-delay before first duck (0-2000ms)
- `input_boolean.ai_duck_allow_manual_override` — I-22: Whether user volume changes during duck are respected
- `input_number.ai_duck_default_volume` — Fallback volume when capture fails and no buddy available
- `entity_config.yaml` `vsync_zones` — Volume sync zone config (players + alexa lists per zone) for buddy fallback (moved from `input_text` in Phase 2)
- `/config/.storage/core.entity_registry` — Read at startup by I-24 alias discovery to match `unique_id` across platforms

## Package Pairing

Pairs with `packages/ai_duck_manager.yaml` which defines all ducking helpers, the ducking flag, volume sync groups, and the `sensor.ai_duck_manager_status` result entity.

## Called By

- **tts_queue.py** — calls `duck_manager_duck` / `duck_manager_restore` around TTS playback
- **Satellite state changes** — automatic via `@state_trigger` on assist_satellite entities
- **8 blueprints (19 sites)** — call `duck_manager_update_snapshot` after `volume_set` during active ducking (wake-up-guard, escalating_wakeup_guard, media_play_at_volume, bedtime_instant, goodnight_negotiator, bedtime_routine, bedtime_routine_plus, voice_play_bedtime_audiobook)
- **Dashboard** — `duck_manager_status` and `duck_manager_force_restore` for debugging

## Notes

- Reference counting is the core design: multiple concurrent duck sources (satellite wake, TTS queue, external) can overlap safely. Only the first session captures volumes, and only the last session ending restores them.
- I-24 (volume aliases): Music Assistant creates separate `media_player` entities that control the same physical speakers as native integrations (Sonos, ESPHome). When a script sets volume on the MA entity, the native entity lags 1-2s (UPnP propagation). Duck manager auto-discovers these aliases at startup by matching `unique_id` in the HA entity registry. During capture, it reads from the MA entity (always has the freshest volume). During restore, it re-reads both alias and native volume — if something changed during the duck session, it restores to the current value instead of the stale snapshot. No per-blueprint `update_snapshot` calls needed for aliased entities. Zero config — aliases are discovered automatically when speakers are added to the duck group.
- The volume buddy system handles unreliable Alexa volume reporting: Alexa devices are mapped to a non-Alexa "buddy" in the same volume_sync group, and the buddy's captured volume is used as fallback.
- I-39 (duck behavior): supports `pause` mode (pause media instead of reducing volume) and `both` mode (pause and reduce). Media is resumed on restore.
- I-22 (manual override): if a user manually adjusts volume during ducking, that entity is skipped during restore to respect the user's intent. `mark_user_adjusted` and `update_snapshot` resolve volume aliases automatically — passing an MA entity ID transparently updates the native entity in the snapshot.
- Crash recovery: the volume snapshot is persisted to `/config/pyscript/duck_snapshot.json` after every duck. On startup, if the file exists, volumes are restored, media that ducking paused is resumed, and the file is cleared. Media is resumed only when the snapshot is at most 10 minutes old (`SNAPSHOT_RESUME_MAX_AGE_S`), so music doesn't start on its own after a long outage; an older snapshot still restores the volumes. The snapshot records `saved_at`; files written before v1.1.16 fall back to their modified time. (Paused media was not resumed before v1.1.14: the startup handler assigned `_was_playing` as a local.)
- Satellite triggers are registered dynamically at startup from `entity_config.yaml` `duck.satellites`. To add/remove satellites: update `entity_config.yaml`, then `pyscript.reload` or HA restart.
