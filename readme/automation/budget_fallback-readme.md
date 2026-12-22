![Budget Fallback -- Per-Satellite Pipeline Switch](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/budget_fallback-header.jpeg)

# Budget Fallback -- Per-Satellite Pipeline Switch

When the AI budget is exhausted (`ai_budget_fallback_active` turns ON), this blueprint saves the current pipeline for each satellite and switches to a fallback assistant without per-call costs (default: the house-wide one). When the flag turns OFF (the midnight reset for a daily-budget fallback, ElevenLabs credits back above the floor for a credit fallback, or a manual toggle), it restores the original pipeline. One instance per satellite, following the same per-satellite pattern as `voice_handoff.yaml`.

## How It Works

```
input_boolean.ai_budget_fallback_active
        |
   +----+----+
   |         |
   v         v
  ON        OFF
   |         |
   v         v
+--------+ +--------+
| Read   | | Read   |
| current| | saved  |
| pipe-  | | pipe-  |
| line   | | lines  |
+--------+ +--------+
   |         |
   v         v
+--------+ +--------+
| Save as| | Restore|
| own at-| | from   |
| tribute| | attrib.|
+--------+ +--------+
   |         |
   v         v
+--------+ +--------+
| Switch | | Select |
| to     | | saved  |
| fall-  | | pipe-  |
| back   | | line   |
+--------+ +--------+
   |         |
   v         v
+--------+ +--------+
| TTS    | | Clear  |
| announce| | attri-|
| (opt.) | | bute   |
+--------+ +--------+
```

## Features

- Automatic pipeline save/restore on budget exhaustion and recovery
- One attribute per satellite on `sensor.ai_budget_saved_pipelines`, so several satellites can switch at the same moment. `state_bridge.py` keeps it across restarts
- A notification when no assistant matches, instead of doing nothing
- Case-insensitive pipeline matching against available options
- Optional TTS announcement when switching to fallback (via HA Cloud TTS)
- Per-instance enable toggle to exclude specific satellites from budget fallback
- The saved entry is cleared after the restore

## Prerequisites

- Home Assistant
- `input_boolean.ai_budget_fallback_active` (set by the budget exhaustion automation)
- `sensor.ai_budget_saved_pipelines` and `pyscript.set_sensor_value` (`pyscript/state_bridge.py`)
- `pyscript/agent_dispatcher.py` (looks up the house-wide fallback assistant)
- `pyscript/tts_queue.py` (for TTS announcement)
- An assistant that uses the built-in Home Assistant agent, or another one without per-call costs (**Settings -> Voice assistants**)

## Installation

1. Copy `budget_fallback.yaml` to `config/blueprints/automation/madalone/`
2. Create automation: **Settings -> Automations -> Create -> Use Blueprint**
3. Create one instance per satellite

## Configuration

<details><summary>① Core</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `satellite` | _(empty)_ | Voice PE satellite entity (assist_satellite domain) |
| `pipeline_select` | _(empty)_ | Select entity controlling this satellite's pipeline |
| `enable_budget_fallback` | `true` | When off, this satellite ignores budget exhaustion |

</details>

<details><summary>② Fallback Configuration</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `fallback_pipeline` | _(empty)_ | Name of the assistant (pipeline) to switch to. Empty = the house-wide fallback assistant, see Technical Notes |
| `announcement_text` | `Budget limit reached. Switching to basic mode.` | TTS announcement text. Empty = skip |
| `tts_speaker` | _(empty)_ | Speaker for the fallback announcement |
| `tts_fallback_voice` | `tts.home_assistant_cloud` | TTS engine entity for fallback announcements |
| `bypass_ducking` | `false` | Skip volume ducking on other speakers during TTS |

</details>

<details><summary>③ Infrastructure</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `fallback_active_entity` | `input_boolean.ai_budget_fallback_active` | Boolean that signals budget fallback is active |
| `saved_pipelines_entity` | `sensor.ai_budget_saved_pipelines` | Sensor that stores each satellite's own assistant as an attribute |

</details>

## Technical Notes

- **Mode:** `restart` -- a new trigger (ON/OFF) cancels the previous run, which is correct for flag-based lifecycle
- **Separate from voice_handoff.yaml by design:** Both use `mode: restart` but have different lifecycles (handoff = per-event, fallback = flag-based). Mixing flows in one blueprint would cause cancellation conflicts
- **Pipeline matching:** Case-insensitive comparison against the satellite's available pipeline options
- **House-wide fallback assistant:** `input_text.ai_budget_fallback_agent`, set in the Dispatcher Profile blueprint. It takes an assistant's name or an agent ID. With an agent ID (default: the built-in Home Assistant agent), the first assistant that uses that agent is chosen
- **Saved assistants:** the state of `sensor.ai_budget_saved_pipelines` is `active` or `idle`; the entries are attributes named after the pipeline select entity
- **Guard clauses:** Only switches if the target pipeline exists in available options and differs from the current pipeline
- **Error handling:** TTS announcement uses `continue_on_error: true`
- **Recovery flow:** when the flag turns off, every satellite instance runs its restore path. The midnight budget reset turns it off for a daily-budget fallback; for an ElevenLabs-credit fallback, the fallback manager turns it off once credits are back above the floor (the midnight reset leaves that one on).

## Changelog

- **v1.2 (2026-12):** Each satellite keeps its own saved assistant, also across restarts. Two satellites that switched at the same moment overwrote each other's entry, and one stayed on the fallback.
- **v1.1 (2026-12):** `fallback_pipeline` is empty by default and then follows the house-wide fallback assistant. **Changed default:** it was `Davis`; if you left it at that and want to keep it, type `Davis`. A notification says so when no assistant matches.
- **v1:** Initial version

## Author

**madalone**

## License

See repository for license details.
