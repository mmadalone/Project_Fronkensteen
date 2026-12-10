# Alexa Presence-Aware Radio -- Music Assistant

![header](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/alexa_presence_radio-header.jpeg)

Say a single phrase to any Alexa device in your home. Home Assistant plays the configured radio station (or other media) on the Music Assistant speaker in the room of the Echo you spoke to, or in the room where presence sensors detect you. One voice command, one Alexa routine, any Echo -- HA handles the room detection. Supports up to 10 additional zone mappings, Follow-Me interlock, and post-play verification.

## How It Works

```
┌──────────────────────────────────────┐
│  "Alexa, turn on Radio Klara"        │
│  (from ANY Echo in the house)        │
└──────────────┬───────────────────────┘
               │
               ▼
┌──────────────────────────────────────┐
│  input_boolean.radio_klara -> ON     │
└──────────────┬───────────────────────┘
               │
               ▼
┌──────────────────────────────────────┐
│  Auto-reset trigger boolean          │
│  (runs FIRST so Alexa can re-fire)   │
└──────────────┬───────────────────────┘
               │
               ▼
┌──────────────────────────────────────┐
│  Gates:                              │
│  ├─ Person home? (optional)          │
│  └─ Voice assistant guard? (opt.)    │
└──────────────┬───────────────────────┘
               │
               ▼
┌──────────────────────────────────────┐
│  Which Echo did you speak to?        │
│  (Alexa Media last_called, last ~6 s;│
│  waits up to echo_wait_seconds)      │
│  ├─ Echo → player list (then old map)│
│  └─ Else (optional) player in the    │
│     Echo's HA area                   │
└──────────────┬───────────────────────┘
               │  none found
               ▼
┌──────────────────────────────────────┐
│  Presence detection (priority order) │
│  ├─ Primary rooms (1:1 mapping)      │
│  ├─ Extra zones 1-10                 │
│  └─ Fallback player                  │
└──────────────┬───────────────────────┘
               │
               ▼
┌──────────────────────────────────────┐
│  Gates:                              │
│  ├─ Target player resolved?          │
│  └─ Target already playing? (opt.)   │
└──────────────┬───────────────────────┘
               │
               ▼
┌──────────────────────────────────────┐
│  Disable Follow-Me (optional)        │
│  Stop/pause other players (opt.)     │
│  Set volume (optional)               │
│  Play media on target speaker        │
│  Verify playback (3s delay)          │
│  Re-enable Follow-Me (optional)      │
└──────────────────────────────────────┘
```

## Features

- One voice command from any Alexa plays in the room of the Echo you spoke to, or in the room where presence is detected
- Echo-room routing (v7): Echo → player list (v8, filled in from dropdowns), or optional same-HA-area match, using Alexa Media Player's `last_called`
- Priority-ordered presence sensor mapping -- first detected room wins
- Up to 10 additional zone mappings for zones sharing speakers with other rooms
- Fallback player when no presence is detected
- Minimum presence duration filter to avoid walk-through false positives
- Optional volume override before playback
- Multiple media types: radio, playlist, album, track, artist
- Configurable enqueue mode (replace, add, play next)
- Radio mode control (player settings, always on, never)
- Auto-reset of trigger boolean for next command
- Optional active playback protection (skip if speaker already playing)
- Optional stop/pause of other configured players with queue preservation
- Follow-Me interlock -- disables during room detection, re-enables after playback starts
- Post-play verification with logbook warning on failure
- Person-home gate and voice assistant guard
- Duck guard snapshot updates after volume changes

## Prerequisites

- Home Assistant 2024.10.0+
- Music Assistant integration with configured media players
- An `input_boolean` helper exposed to Alexa via HA Cloud
- An Alexa Routine that turns the boolean ON on voice command
- Presence sensors (Aqara FP2, PIR, or any binary_sensor)
- For Echo-room routing (optional): the Alexa Media Player custom integration (HACS), which provides `last_called`; for the area match, areas set in Home Assistant on the Echoes and on the speakers. Without Alexa Media the wait times out and presence applies.

## Installation

1. Copy `alexa_presence_radio.yaml` to `config/blueprints/automation/madalone/`
2. Create automation: **Settings -> Automations -> Create -> Use Blueprint**

## Configuration

<details>
<summary><strong>Section 1 -- Trigger & Room Mapping</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Trigger entity | _(required)_ | `input_boolean` that fires this automation when Alexa turns it ON. |
| Presence sensors | `[]` | Binary sensors in priority order -- first ON sensor wins. |
| Music Assistant players | `[]` | MA players mapped 1:1 with presence sensors (same order). |
| Alexa device → player list (`echo_map`) | _(empty list)_ | A list you fill in from dropdowns (v8, needs Home Assistant 2025.7). Each row is an Echo (only Alexa Media Player devices are offered) and a Music Assistant player, e.g. `media_player.kitchen_echo` → `media_player.living_room_ma`. Rows show friendly names and can be added, edited, deleted and reordered. When the Echo you spoke to has a row, its player wins over presence and over the area match. A player that is unavailable or doesn't exist is skipped. Use it for an Echo with no area, or a room without a speaker. |
| Alexa device → player map, old text format | _(empty)_ | The v7 text field. Still works, and is checked after the list. `alexa_entity=player_entity` pairs, separated by commas or one per line (e.g. `media_player.kitchen_echo=media_player.kitchen_ma`). An unavailable or missing player is skipped. |
| Play in the room of the Echo you spoke to (by area) | `false` | When on, plays on the first configured player (target players, extra-zone players, fallback player) in the same Home Assistant area as the Echo you spoke to. The player list and the old text map override it. |
| Wait for the Echo to be known (seconds) | `8` (0-15) | How long to wait for Alexa Media Player to report which Echo you spoke to before falling back to presence. 0 = don't wait. Only used when the player list or the old text map is set, or the area match is on. |
| Fallback player | _(empty)_ | Speaker to use when no room has presence. |

</details>

<details>
<summary><strong>Section 2 -- Additional Zone Mappings</strong> (up to 10 slots)</summary>

Each slot has two inputs:

| Input | Default | Description |
|-------|---------|-------------|
| Extra zone N -- Presence sensor | _(empty)_ | Binary sensor for the extra zone. Leave empty if unused. |
| Extra zone N -- Music Assistant player | _(empty)_ | Target speaker -- can reuse a primary room speaker. |

</details>

<details>
<summary><strong>Section 3 -- Media & Playback</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Radio station or media | _(empty)_ | Name or content ID as it appears in the MA library. |
| Media type | `radio` | radio, playlist, album, track, or artist. |
| Enqueue mode | `replace` | Replace queue, add to queue, or play next. |
| Radio mode | `Use player settings` | Use player settings, Always, or Never. |

</details>

<details>
<summary><strong>Section 4 -- Volume Settings</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Set volume before playback | `false` | Enable to override speaker volume before play. |
| Volume level | `25` % | Target volume (0-100). Only applied when volume override enabled. |

</details>

<details>
<summary><strong>Section 5 -- Behaviour & Safety</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Auto-off trigger | `true` | Turn input_boolean OFF after playback starts. |
| Skip if already playing | `false` | Do not interrupt active playback on the target. |
| Minimum presence time | `0s` | Presence must be continuous for this duration before room counts. |
| Stop other players | `false` | Stop/pause all other configured players before playback. |
| Pause instead of stop | `false` | Preserve queues on other players (requires stop enabled). |
| Disable Follow-Me | `false` | Turn off Follow-Me toggle when radio starts. |
| Follow-Me entity | _(empty)_ | `input_boolean` controlling the Follow-Me automation. |

</details>

<details>
<summary><strong>Section 6 -- Infrastructure</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Ducking flag entity | `input_boolean.ai_ducking_flag` | Boolean indicating audio ducking is active. |
| Duck guard enabled | `input_boolean.ai_duck_guard_enabled` | Duck guard system toggle. |

</details>

<details>
<summary><strong>Section 7 -- Advanced Options</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Require person home | `false` | Only run when at least one selected person is home. |
| Persons | `[]` | Person entities to check. |
| Voice assistant guard | _(empty)_ | `input_boolean` that blocks during active voice pipelines. |

</details>

## Technical Notes

- **Mode:** `single` (silent on overflow)
- The auto-reset of the trigger boolean runs BEFORE any condition that could abort, ensuring Alexa can always re-trigger
- Extra zone pairs are filtered at template resolution time -- empty slots are silently skipped
- Post-play verification waits 3 seconds then checks player state; logs a warning if not playing/buffering
- Follow-Me is disabled before room detection and re-enabled after playback starts, so the radio follows the user between rooms
- Echo-room routing only runs when the player list or the old text map is set, or the area match is on; otherwise nothing waits and behaviour is unchanged
- The Echo you spoke to comes from Alexa Media Player's `last_called`, and only a request made within about 6 seconds before the trigger counts; if two Echoes qualify, the newest wins. (The trigger usually comes 1-3 s after you speak, so an earlier request on another Echo is ignored.) Alexa Media debounces `last_called` (about 3.5 s) and retries routine history (about 4 s), so the routine can start this automation before it knows. If no fresh request is known yet, the automation waits up to `echo_wait_seconds` until one shows up, then falls back to presence. A trigger that doesn't come from Alexa (dashboard, another automation) therefore waits the full time first, and because the mode is `single`, a second play command during that wait is ignored
- Speaker order: Echo → player list row, then the old text map entry, then (if the area match is on) the first configured player in the Echo's area, then presence sensors, then the fallback player. A mapped player (from the list or the old text map) that is unavailable or doesn't exist is skipped and the next step is tried

## Changelog

- **v8 (2026-12-10):** The Alexa device map is now a list you fill in from dropdowns (new input `echo_map`): an Echo and a Music Assistant player per row. **Needs Home Assistant 2025.7** (`min_version` raised from 2024.10.0). The old text input `alexa_device_map` still works, is checked after the list, and now accepts pairs separated by commas or one per line. Order: list rows, old text map, area match, presence. **Behaviour change:** a mapped player that is unavailable or doesn't exist is now skipped (it falls through to the area match, then presence); in v7 the radio tried to play there.
- **v7:** Echo-room routing -- optional `echo_area_routing` plays on the speaker in the same HA area as the Echo you spoke to (the Alexa device map still overrides it), and `echo_wait_seconds` (default 8) waits for Alexa Media to report the Echo. **Behaviour change for device-map users:** v6 accepted a `last_called` of any age, so a radio started from the dashboard went to wherever Alexa was last used, even hours earlier; v7 only accepts a request made within about 6 s before the trigger.
- **v6:** Post-play verification with logbook warning, explicit defaults on all optional entity inputs (AP-17, AP-44)
- **v5:** Follow-Me interlock -- disables during room detection, re-enables after playback
- **v4:** Folded trigger_entity into Stage 1, de-duplicated zone slot descriptions

## Author

**madalone**

## License

See repository for license details.
