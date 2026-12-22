# Centralized TTS Queue Manager and Audio Pipeline

Routes all TTS speech and media playback through a priority queue with presence-aware speaker targeting, automatic ducking on supported speakers, volume management, broadcast mode, and higher-priority preemption. Tracks TTS character counts and per-agent costs for the budget system. Part of DC-3, DC-10, and DC-11 of the Voice Context Architecture.

## Services

| Service | Parameters | Returns | Description |
|---------|-----------|---------|-------------|
| `pyscript.tts_queue_speak` | `text` (str), `voice` (str), `priority` (int, default 3: 0=emergency..4=ambient), `cache` (str, default "none": static/daily/session/none), `target_mode` (str, default "presence": presence/explicit/broadcast/source_room), `target` (str), `volume_level` (float), `announce` (bool, default true), `duck` (bool, default true), `chime_path` (str), `chime_duration_ms` (int, default 0), `media_file` (str), `voice_id` (str), `restore_volume` (bool, default false), `volume_restore_delay` (int, default 8), `agent` (str), `metadata` (dict), `fallback_speaker` (str, presence mode only) | `{status, op, queue_length, priority, speaker, preempted, test_mode, cache_hit, cache_key}` | Enqueue TTS or audio for prioritized playback. Core entry point for all audio output. `fallback_speaker`: plays there when no presence sensor sees anyone or presence is down, before the house no-presence speaker and the default speaker; skipped when unavailable; used even when the house reads as away, so pass it only for on-demand requests; empty = no change. `supports_response="only"`. |
| `pyscript.tts_queue_clear` | `target` (str, optional) | `{status, op, cleared}` | Remove pending items from queue. If target specified, only remove items for that speaker. `supports_response="optional"`. |
| `pyscript.tts_queue_stop` | `target` (str, optional) | `{status, op, cleared}` | Stop current playback AND clear queue. If target specified, only stop/clear that speaker. `supports_response="optional"`. |
| `pyscript.tts_queue_flush_deferred` | (none) | `{status, op, flushed}` | Move items deferred during phone calls back to main queue and trigger processing. `supports_response="optional"`. |
| `pyscript.tts_cache_generate` | `text` (str, required), `voice` (str, required), `cache` (str, default "static") | `{status, op, key}` | Generate TTS and save to cache without playing. For pre-warming. `supports_response="only"`. |
| `pyscript.tts_rebuild_speaker_config` | (none) | `{status, ...}` | Scan media_player entities for area-assigned speakers, merge with `tts_speaker_config.json`, write back. Invalidates speaker cache, reloads it and republishes `sensor.ai_tts_speaker_map`. `supports_response="only"`. |

## Triggers

| Trigger | Function | Condition |
|---------|----------|-----------|
| `@event_trigger("tts_queue_item_added")` | `_on_queue_item_added` | Process queue when new item added. Serialized via lock. |
| `@event_trigger("tts_queue_flush_deferred")` | `_on_flush_deferred` | Process queue after deferred items flushed. |
| `@state_trigger("input_boolean.ai_tts_test_mode")` | `_on_tts_test_mode_changed` | Toggle ON: swap all ElevenLabs pipelines to HA Cloud. Toggle OFF: restore from backup. |
| `@time_trigger("startup")` | `tts_queue_startup` | Create cache dir, load TTS entity remap, rebuild speaker config, restore budget counters from L2, auto-restore orphaned TTS test backups. |
| `@time_trigger("cron(*/30 * * * *)")` | `_budget_periodic_save` | Save budget counters to L2 every 30 minutes. |
| `@time_trigger("cron(0 0 * * *)")` | `tts_queue_daily_housekeeping` | Cache cleanup (daily/expired/size eviction), HA TTS dir cleanup, reset daily budget counters. |
| `@time_trigger("cron(* * * * *)")` | `_tts_queue_stuck_watchdog` | Detect and recover from stuck queue processor (every 60s). |

## Key Functions

### Speaker Routing
- `_resolve_speaker(target_mode, target, fallback_speaker)` -- Resolve speaker based on mode: presence (scan FP2 zones by priority), explicit, broadcast, source_room. See "Presence routing and the no-presence speaker" in Notes.
- `_zone_presence_entities()` -- Zone name to presence sensor map, read from `sensor.ai_zone_map` (published from `entity_config.yaml` `fp2_zones`) on every call. Falls back to the legacy `binary_sensor.fp2_presence_sensor_<zone>` names only while the map is not yet published (boot).
- `_presence_fallback()` -- Returns whether `binary_sensor.ai_presence_degraded` is on and the house-wide no-presence speaker. `_resolve_speaker` treats presence as down only when there is a speaker to use (the caller's or the house-wide one).
- `_available_fallback(speaker)` -- Normalises a caller's `fallback_speaker`; empty when unset or unavailable.
- `_publish_speaker_map()` -- Publishes the loaded speaker cache on `sensor.ai_tts_speaker_map`. Runs after every cache load.
- `_get_default_speaker()` -- Fallback speaker from helper or hardcoded default.
- `_rebuild_speaker_config()` -- Auto-discover speakers from entity registry area assignments + merge with config file.
- `_discover_speakers_from_registry_sync(registry_file)` -- Read entity registry, extract area-assigned media_players. `@pyscript_executor`.

### Playback
- `_play_tts(speaker, text, voice, ...)` -- Core TTS playback. Handles voice remap, mood and voice_id options, and the HA Cloud fallback.
- `_dispatch_speech(speaker, voice, message, options, volume_level)` -- Send one message to one speaker: `tts.speak`, or on Sonos with a volume the same `play_media` announcement that `tts.speak` makes, plus its own volume.
- `_speech_is_playing(speaker, mixes_in)` -- Is somebody talking on this speaker, as opposed to music playing? Used by conflict mode `wait` and by the hold after an announcement.
- `_play_media(speaker, media_file)` -- Raw audio file playback via `media_player.play_media`.
- `_play_item(item)` -- Process a single queue item: resolve cache, set volume, play TTS or media, wait for completion. Includes ElevenLabs credit gate (swaps to HA Cloud when fallback active or credits below floor).
- `_wait_for_playback_done(speaker, est_secs, gen_buf)` -- For items without announce mode: wait for the speaker to start playing (up to the generation buffer + 5 s), then for it to stop (0.3 s debounce), then `input_number.ai_tts_post_buffer`. A speaker that never reports `playing` (Echoes) gets the text-length estimate instead. Bounded by the estimate + the playback timeout.
- `_end_duck_session(session_id)` -- End the duck manager session with `wait_for_playback: false`, after the wait above.
- `_wait_announce_edge(speaker, est_secs, gen_buf)` -- For announce-native items on ESPHome players and their Music Assistant twins: wait for the speaker to start playing, then end the item on its `playing → idle` edge (0.3 s debounce). Returns `(done, seconds_spent)`; `done=False` falls back to the text-length estimate.
- `_discover_speaker_types_sync(registry_file)` -- Read the entity registry at startup: ESPHome players with their Music Assistant twins, and Sonos players. `@pyscript_executor`.
- `_stop_playback(speaker)` -- Stop playback on one or multiple speakers.

### Queue Management
- `_queue_add_sync(item)` -- Add item to priority-sorted queue. Thread-safe.
- `_queue_pop_sync()` -- Pop highest-priority item. Thread-safe.
- `_maybe_preempt(new_priority)` -- If new priority is higher than current playback, stop current speaker.
- `_process_queue()` -- Main queue processing loop. Serialized via lock.

### Caching
- `_cache_key_sync(text, voice)` -- SHA256 hash of text+voice for cache key. `@pyscript_compile`.
- `_cache_check_sync(key)` -- Check if cached audio file exists. `@pyscript_compile`.
- `_cache_save_sync(key, source_path, duration, hint)` -- Copy TTS output to cache dir. `@pyscript_compile`.
- `_cache_cleanup_daily_sync()` -- Remove non-static cache entries daily. `@pyscript_compile`.
- `_cache_evict_by_size_sync(max_size_mb, protect_age_hours)` -- LRU eviction when cache exceeds size limit. `@pyscript_compile`.

### Budget Tracking
- `_increment_counter_by(entity_id, amount)` -- Increment budget counter (used for TTS char counting).
- `_budget_restore_from_l2()` -- Restore budget counters from L2 on startup with exponential backoff retry.
- `_budget_save_to_l2()` -- Save counters + per-agent breakdown to L2.

### Sanitization
- `_sanitize_tool_narration(text)` -- Strip leaked function names, JSON fragments, entity IDs, URLs, email artifacts, and other non-speech content from LLM output before TTS.

## State Dependencies

- `input_boolean.ai_tts_queue_active` -- Kill switch (off = reject all TTS)
- `input_boolean.ai_test_mode` -- Test mode
- `input_boolean.ai_tts_test_mode` -- TTS test mode (state trigger: swap ElevenLabs pipelines to HA Cloud)
- `input_boolean.ai_budget_fallback_active` -- Budget fallback flag (swap ElevenLabs to HA Cloud)
- `input_text.ai_default_speaker` -- Default speaker entity
- `input_text.ai_no_presence_speaker` -- House-wide no-presence speaker (empty = off)
- `sensor.ai_tts_speaker_map` -- Output (see Package Pairing)
- `binary_sensor.ai_presence_degraded` -- On when presence counts as down (see `packages/ai_presence_fallback.yaml`)
- `input_number.ai_tts_max_timeout` -- Playback timeout (default 30s)
- `input_number.ai_tts_chars_today` -- Output: daily TTS character counter
- `input_number.ai_llm_calls_today`, `ai_llm_tokens_today`, `ai_tts_calls_today`, `ai_stt_calls_today` -- Budget counters
- `input_number.ai_tts_cache_static_max_days`, `ai_tts_cache_max_size_mb`, `ai_tts_cache_protect_hours` -- Cache eviction settings
- `input_number.ai_elevenlabs_credit_floor` -- ElevenLabs credit floor for fallback
- `sensor.elevenlabs_credits_remaining` -- Current ElevenLabs credits
- Presence sensors -- one per zone, mapped in `entity_config.yaml` `fp2_zones` and read through `sensor.ai_zone_map`
- `input_boolean.ai_fp2_zone_*_enabled` -- Per-zone toggles

## Package Pairing

Pairs with `packages/ai_tts_queue.yaml` (kill switch, default speaker, playback timeout, cache settings) and `packages/ai_budget.yaml` (daily counters, cost sensors, budget fallback). Status sensor: `sensor.ai_tts_queue_status`. Speaker map sensor: `sensor.ai_tts_speaker_map` (state = number of speakers; attributes `speakers` = each speaker once in zone-priority order, `zone_speaker_map`, `zone_priority`). It is built from `tts_speaker_config.json` at startup and after `pyscript.tts_rebuild_speaker_config`. Templates and blueprints read it because they can't read the JSON file; `alexa_on_demand_briefing` uses `speakers` as its default candidates for the Echo area match.

## Called By

- **Every module that produces audio**: `notification_dedup.py`, `proactive_briefing.py`, `voice_handoff.py`, and all TTS-producing blueprints
- **Budget system**: Counter values read by `sensor.ai_total_daily_cost` template sensor and `ai_budget.yaml` package
- **Blueprints**: All blueprint TTS calls route through `tts_queue_speak`

## Notes

- **Thread safety**: Queue operations use `threading.Lock`. Only one `_process_queue` runs at a time.
- **Priority preemption**: Higher-priority item triggers `media_stop` on current speaker. Preempted items are NOT re-queued (truncated, not retried).
- **Ambient queue cap**: Maximum 3 ambient (priority 4) items in queue to prevent flood.
- **Tool narration sanitization**: Extensive regex patterns strip leaked function names, JSON fragments, entity IDs, URLs, CSS, email artifacts, and other non-speech content before TTS playback.
- **ElevenLabs credit gate**: In `_play_item`, ElevenLabs voices are swapped to HA Cloud when budget fallback is active OR credits are below floor. Fail-open design.
- **Voice agent map**: Maps TTS entity to agent name (rick, quark, kramer, deadpool, portuondo, custom) for per-agent budget tracking.
- **Speaker config**: Zone-to-speaker mapping auto-discovered from entity registry area assignments, merged with manual `tts_speaker_config.json`, cached in memory.
- **Cache tiers**: static (90-day expiry), daily (cleaned daily), session (cleaned daily), none (no caching). Cache check before TTS generation to avoid duplicate API calls.
- **Budget persistence**: Counters saved to L2 every 30 minutes and at midnight. Restored from L2 on startup with 3-attempt exponential backoff.
- **Deferred queue**: Everything but priority 0 is held while somebody is on the phone and goes back into the queue when the call ends. `tts_queue_speak` then returns `held: true` (with `status: queued`).
- **Too old to say**: `max_age_minutes` (optional) drops an item that had to wait longer. `0` = never too old; empty or `house` = `input_number.ai_tts_max_age_minutes` (15; until that helper exists, 15 applies too), and then priority 0 and 1 are never too old. It is checked right before playback.
- **Ducked players come back after the speech, not during it**: items without announce mode (and speakers that can't announce, such as Echoes) lower other players through the duck manager. `_play_item()` only starts the audio, so once audio was started it hands the session to `_process_queue()`, which ends it after `_wait_for_playback_done()`; the speaker's own volume (`restore_volume`) comes back after the other players. Until 2026-12-20 the session ended right after the start, and the duck manager's guess brought everything back 5.3 s later, in the middle of longer answers. `tts_queue_item_completed` for these items now comes at the end of the speech, before the volumes come back.
- **Not played is never reported as spoken**: held, dropped and skipped items fire `tts_queue_item_completed` with `completed: false` and a `reason` (`held`, `too_old`, `speaker_busy`, `nothing_to_say`, next to the older ones such as `disabled`), without waiting for audio that isn't there. A held item fires again with `completed: true` when it really plays.
- **When an announcement counts as finished**: announce-native items normally wait a text-length estimate (`max(2, chars / 11) + generation buffer`), extended while the speaker still reports playing. That estimate overshoots by 4–8 s on short lines, and everything that waits for the queue to go idle (handoff greetings, farewells, notifications) waited with it. **ESPHome media players and their Music Assistant twins** (found at startup in the entity registry, no hardcoded IDs) report `playing → idle` at the real end of an announcement, so for them the item ends on that edge: about 0.3 s after the audio stops. That applies only when the start of playback was seen and the speaker was not already playing something before (music underneath never leaves `playing`). Sonos and other announce-capable players keep the estimate, because their state doesn't follow announcements. The estimate is only extended while the speaker can be playing speech, never because of music. The worst case is unchanged (estimate + playback timeout).
- **Music is not speech**: "playing" can mean either. On Sonos it is always music, because announcements are a separate layer there. On ESPHome players it counts as speech for the first 60 s and as music after that. Conflict mode `wait` (`input_select.ai_tts_conflict_mode`) waits for speech only, up to the playback timeout; an announcement goes over music at once. On a speaker that can't announce, speech would replace the music, so `wait` still waits there. "Can announce" is the player's `MEDIA_ANNOUNCE` feature (1048576).
- **Volume on Sonos**: with `volume_level` set, a Sonos announcement carries its own volume (`extra: volume`). Sonos lowers the music and brings it back by itself, the speaker's own volume never changes, and `restore_volume` has nothing to do. Sonos has a minimum for this of around 10%, and S1 models may ignore it. Other speakers are turned up and, with `restore_volume`, back down.
- **Presence routing and the no-presence speaker**: with `target_mode: presence`, the zone scan looks at the sensors mapped in `entity_config.yaml` `fp2_zones` (zones without a configured sensor are skipped). When someone is home and a house-wide speaker is set in `input_text.ai_no_presence_speaker`, the scan is skipped entirely if `binary_sensor.ai_presence_degraded` is on, and the house-wide speaker is also used when the scan finds nobody. With no house-wide speaker set, or nobody home, nothing changes. A caller can pass its own `fallback_speaker` (presence mode only): it comes before the house-wide speaker in both cases (presence down, nobody detected), and it is used even when the house reads as away, so it suits on-demand requests only. It is skipped when unavailable. The speaker is chosen in this order: zone speaker (scan) -> caller `fallback_speaker` -> house-wide no-presence speaker -> `input_text.ai_default_speaker` -> first known speaker. Package and threshold: `readme/packages/ai_presence_fallback-readme.md`.
- **Changelog**: the zone-to-sensor mapping used to be built as `binary_sensor.fp2_presence_sensor_<zone>`; it now comes from `fp2_zones`, and the internal `fp2_zone_entities` cache key was removed. Added the no-presence speaker fall-through. 2026-12-10: added `sensor.ai_tts_speaker_map` (speaker cache now loads at startup) and the optional `fallback_speaker` field on `tts_queue_speak`; with presence down, the caller's speaker is now used even when no house-wide speaker is set. 2026-12-20: music is no longer taken for speech (announcements over music waited 30 s and held the raised volume 30 s too long), Sonos announcements have their own volume, the announce check tests the right feature flag, and no more `media_play` to a satellite after a handoff. Also 2026-12-20: `max_age_minutes`, `held`, and `completed: false` for items that weren't played.
