# Alexa Presence-Aware Radio Stop -- Music Assistant

![header](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/alexa_presence_radio_stop-header.jpeg)

Say "stop the music" (or any phrase you configure) to any Alexa device in your home. Home Assistant stops all configured Music Assistant players, or -- with presence-aware mode enabled -- only the player in the room where you currently have presence. With Echo-room routing (v7) it stops only the player in the room of the Echo you spoke to, when that player is playing. Companion blueprint to the Alexa Presence-Aware Radio blueprint for a complete voice-controlled radio system.

## How It Works

```
┌──────────────────────────────────────────┐
│  "Alexa, turn on Stop Radio"             │
│  (from ANY Echo in the house)            │
└──────────────────┬───────────────────────┘
                   │
                   ▼
┌──────────────────────────────────────────┐
│  input_boolean.stop_radio -> ON          │
└──────────────────┬───────────────────────┘
                   │
                   ▼
┌──────────────────────────────────────────┐
│  Auto-reset trigger boolean              │
│  (runs FIRST -- next command always      │
│   works even if stop fails)              │
└──────────────────┬───────────────────────┘
                   │
┌──────────────────────────────────────────┐
│  Optional Echo-room check (v7):          │
│  Echo you spoke to (last_called, ~6 s)   │
│  -> its player (list, old map, HA area)  │
│  Playing/buffering -> stop ONLY that one │
│  Otherwise -> continue below             │
└──────────────────┬───────────────────────┘
                   │
          ┌────────┴────────┐
          ▼                 ▼
┌──────────────────┐ ┌──────────────────────┐
│  Stop All mode:  │ │  Presence mode:      │
│  Stop EVERY      │ │  Check sensors ->    │
│  configured      │ │  Stop only current   │
│  MA player       │ │  room's player       │
└────────┬─────────┘ └──────────┬───────────┘
         └──────────┬───────────┘
                    ▼
┌──────────────────────────────────────────┐
│  Optional: Reset radio trigger booleans  │
└──────────────────────────────────────────┘
```

## Features

- One voice command from any Alexa stops Music Assistant playback
- Two modes: stop all configured players, or presence-aware (only current room)
- Pause instead of stop option to preserve queues for later resume
- Auto-reset of trigger boolean for next command
- Optional reset of companion radio dispatch booleans
- Presence-aware stop uses 1:1 sensor-to-player mapping
- Falls back to stopping all players if no presence detected in presence mode
- Echo-room stop (v7, list picker in v8): stops only the player in the room of the Echo you spoke to, when it is playing or buffering

## Prerequisites

- Home Assistant 2024.10.0+
- Music Assistant integration with configured media players
- An `input_boolean` helper exposed to Alexa via HA Cloud
- An Alexa Routine that turns the boolean ON on voice command
- (Optional) Presence sensors for room-aware stop mode
- (Optional) For Echo-room stop: the Alexa Media Player custom integration (HACS), which provides `last_called`; for the area match, areas set in Home Assistant on the Echoes and on the players. Without Alexa Media the wait times out and the stop works as configured.

## Installation

1. Copy `alexa_presence_radio_stop.yaml` to `config/blueprints/automation/madalone/`
2. Create automation: **Settings -> Automations -> Create -> Use Blueprint**

## Configuration

<details>
<summary><strong>Section 1 -- Trigger</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Trigger entity | _(required)_ | `input_boolean` that fires this automation when Alexa turns it ON. |

</details>

<details>
<summary><strong>Section 2 -- Player Selection</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Music Assistant players | `[]` | All MA players that can be stopped by this automation. |

</details>

<details>
<summary><strong>Section 3 -- Stop Mode</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Presence-aware stop | `false` | Only stop the player in the room where presence is detected. |
| Presence sensors | `[]` | Binary sensors mapped 1:1 with the players list (same order). |
| Alexa device → player list (`echo_map`) | _(empty list)_ | A list you fill in from dropdowns (v8, needs Home Assistant 2025.7). Each row is an Echo (only Alexa Media Player devices are offered) and a Music Assistant player, e.g. `media_player.kitchen_echo` → `media_player.living_room_ma`. Rows show friendly names and can be added, edited, deleted and reordered. When the Echo you spoke to has a row and its player is playing, only that player is stopped. Overrides the area match. |
| Alexa device → player map, old text format | _(empty)_ | The v7 text field. Still works, and is checked after the list. `alexa_entity=player_entity` pairs, separated by commas or one per line. |
| Stop in the room of the Echo you spoke to (by area) | `false` | When on, only the player that shares a Home Assistant area with the Echo you spoke to is stopped, if it is playing. If it isn't playing (the music moved to another room), the stop works as configured above. The player must be in the players list. |
| Wait for the Echo to be known (seconds) | `7` (0-15) | How long to wait for Alexa Media Player to report which Echo you spoke to. 0 = don't wait. Only used when the player list or the old text map is set, or the area match is on. |

</details>

<details>
<summary><strong>Section 4 -- Behaviour</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Auto-off trigger | `true` | Reset the input_boolean after stopping. |
| Pause instead of stop | `false` | Preserve queues for later resume. |
| Turn off radio booleans | `false` | Also reset companion radio dispatch trigger booleans. |
| Radio trigger booleans | `[]` | `input_boolean` entities used by radio dispatch automations. |

</details>

## Technical Notes

- **Mode:** `restart` (silent on overflow)
- The auto-reset runs first so the next command works even if the stop action fails
- In presence-aware mode, if no presence is detected, falls back to stopping all configured players
- All stop/pause actions use `continue_on_error: true` for resilience
- A `debug_summary` trace variable captures mode, Echo (`echo=`), Echo player (`echo_player=`), target count, pause flag, and reset flag for troubleshooting
- Echo-room stop only runs when the player list or the old text map is set, or the area match is on; otherwise nothing waits and behaviour is unchanged
- The Echo you spoke to comes from Alexa Media Player's `last_called`, and only a request made within about 6 seconds before the trigger counts; if two Echoes qualify, the newest wins. If none is known yet, the automation waits up to `echo_wait_seconds` until one shows up, then stops as configured
- The Echo's player is found via the Echo → player list first, then the old text map, then (if the area match is on) the first player in `players_to_stop` in the same HA area. If it is playing or buffering, only it is stopped; otherwise the stop works as before (presence-aware or all), so a stop still works when the music moved to another room

## Changelog

- **v8 (2026-12-10):** The Alexa device map is now a list you fill in from dropdowns (new input `echo_map`): an Echo and a Music Assistant player per row. **Needs Home Assistant 2025.7** (`min_version` raised from 2024.10.0). The old text input `alexa_device_map` still works, is checked after the list, and now accepts pairs separated by commas or one per line. The stop rule is unchanged: the Echo's player is stopped alone only when it is playing or buffering.
- **v7:** Echo-room stop -- new inputs `alexa_device_map`, `echo_area_routing` (default off) and `echo_wait_seconds` (default 7). Stops only the player in the room of the Echo you spoke to when it is playing or buffering; otherwise the previous behaviour. `debug_summary` now includes `echo=` and `echo_player=`.
- **v6:** Empty-list guard on stop/pause action (AP-16), folded-string fix on condition template, `default: []` on auto-reset choose, debug_summary trace variable
- **v5:** Empty player_list guard in stop_targets template (AP-16), folded-string fixes, explicit `default: []`
- **v4:** Template hardening -- `| int(-1)` guard, trigger `id:`, all inputs in variables, `continue_on_error`
- **v3:** Template safety (`| default()`), section naming/dividers, explicit `conditions: []`

## Author

**madalone**

## License

See repository for license details.
