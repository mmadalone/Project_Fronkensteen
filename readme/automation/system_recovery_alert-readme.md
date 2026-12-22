# AI System Recovery Alert (v2.4.0)

Fires when self-repair gives up on a health category: the repairs didn't help, or the fault can't be repaired automatically (a broken settings file, missing helpers). Sends a persistent notification that says what is wrong and what to do, optionally pushes to a mobile device, and optionally announces via TTS using the full voice stack (dispatcher, presence routing, follow-me bypass). One instance is usually sufficient, but multiple instances can be created with different category filters or notification targets.

## How It Works

```
┌──────────────────────────────────────┐
│  TRIGGER                              │
│  event: ai_recovery_exhausted         │
│  or:    ai_recovery_alert             │
│  (fired by self-healing engine)       │
└──────────────┬───────────────────────┘
               │
               ▼
┌──────────────────────────────────────┐
│  Category filter                      │
│  (empty = all categories pass)        │
└──────────────┬───────────────────────┘
               │ pass
               ▼
┌──────────────────────────────────────┐
│  1. Persistent notification           │
│  (always — problem, advice, attempts) │
└──────────────┬───────────────────────┘
               │
               ▼
┌──────────────────────────────────────┐
│  2. Mobile push (if configured)       │
└──────────────┬───────────────────────┘
               │
               ▼
┌──────────────────────────────────────┐
│  3. TTS announcement (if enabled     │
│     + satellite resolved)             │
│                                       │
│  3a. Dispatcher resolution            │
│      (or direct agent)                │
│  3b. Claim follow-me bypass           │
│  3c. LLM announcement via             │
│      conversation.process             │
│  3d. TTS delivery via queue           │
│  3e. Release follow-me bypass         │
└──────────────────────────────────────┘
```

## Features

- Event-driven triggers from `system_recovery.py`: `ai_recovery_exhausted` (repairs tried, didn't help) and `ai_recovery_alert` (nothing to repair it with)
- Persistent notification always created: what is wrong, what to do, how often self-repair tried. It disappears by itself when the category works again
- Optional mobile push notification via configurable notify target
- Full voice stack for TTS announcements:
  - AI dispatcher for dynamic agent selection (or direct agent fallback)
  - Presence-based satellite routing (first occupied zone wins)
  - LLM-generated announcement text via `conversation.process` with alert data context
  - Follow-me bypass (refcount claim/release) during announcement
- Category filtering: comma-separated list to alert on specific subsystems only
- Configurable announce mode and output volume

## Prerequisites

- Home Assistant 2024.10.0+
- `system_health.py` + `system_recovery.py` (fire the two events)
- Pyscript modules: `agent_dispatcher` (`agent_dispatch`), `tts_queue` (`tts_queue_speak`)
- `input_boolean.ai_dispatcher_enabled` (dispatcher gate)
- Refcount bypass scripts (claim + release)
- Presence sensors + paired media player satellites (for TTS routing)

## Installation

1. Copy `system_recovery_alert.yaml` to `config/blueprints/automation/madalone/`
2. Create automation: **Settings -> Automations -> Create -> Use Blueprint**

## Configuration

<details><summary>① Core</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `notify_target` | _(empty)_ | Mobile push target (e.g., `notify.mobile_app_phone`). Empty = skip mobile push. Useful next to TTS: when the speech system itself is broken, the spoken alert can't play |
| `enable_tts` | `false` | Announce recovery failure via TTS using the full voice pipeline |
| `conversation_agent` | `Rick` | Voice Assistant pipeline used for the alert. Overridden when dispatcher is enabled |
| `alert_prompt` | _(see below)_ | LLM instructions for announcement tone. Category, problem, advice, attempts, and grade are auto-appended |
| `alert_fallback_text` | _(see below)_ | Spoken when the agent gives no usable reply. Variables: `evt_label`, `evt_problem`, `evt_advice`, `evt_category`, `evt_attempts`, `evt_grade` |

Default alert prompt:
> Part of the AI system is broken and self-repair couldn't fix it. Announce this briefly and clearly as a system alert. Keep it to one or two sentences. Say what is wrong in plain words, without file names or entity IDs, and that manual attention is needed.

Default fallback text:
> System alert: self-repair couldn't fix {{ evt_label }}. Please check the notification.

</details>

<details><summary>② Presence Routing</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `presence_sensors` | `[]` | Binary sensors indicating room occupancy. Order matters -- first occupied zone wins |
| `target_satellites` | `[]` | Media players for announcement, paired with presence sensors (same index order) |
| `no_presence_speaker` | `""` | Speaker (`media_player`) for the announcement when presence can't place anyone. Empty = use the house-wide speaker `input_text.ai_no_presence_speaker` (if set) |
| `no_presence_mode` | `home` | When to use the no-presence speaker: `home` = only when someone is home, `always` = also when nobody is home, `never` = never speak the alert without presence (the persistent notification and mobile push still go out) |
| `presence_down_threshold` | `house` | How many of this automation's own presence sensors must be down before presence counts as down: `house` = follow the house-wide helper, `all` = all of them, or type a number. Sensors that don't exist are not counted. Invalid values fall back to `house`. Only matters when a no-presence speaker is available |

**No-presence speaker precedence:** `no_presence_mode` decides when the speaker may be used: `home` = only when someone is home, `always` = also when nobody is home, `never` = don't speak the alert (the persistent notification and mobile push still go out). When it may be used, this instance's `no_presence_speaker` is tried first, then the house-wide `input_text.ai_no_presence_speaker`, then no spoken alert. It is used when presence is down (the room scan is skipped) or when no presence sensor sees anyone. "Down" is judged by `presence_down_threshold`: `house` (default) follows the house-wide `input_number.ai_presence_fallback_threshold`, which counts the house's sensor list; `all` means all of this automation's own presence sensors; a number N means N of them. Invalid values fall back to `house`. The threshold only matters when a no-presence speaker is available. With no speaker set, nothing changes. See `readme/packages/ai_presence_fallback-readme.md`.

</details>

<details><summary>③ Filtering</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `category_filter` | _(empty)_ | Comma-separated categories to alert on. Empty = all categories. Options: `status_sensors`, `services`, `memory_db`, `tts_queue`, `pipeline_entities`, `json_configs`, `helpers` |

</details>

<details><summary>④ TTS Configuration</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `tts_announce` | `false` | Use announce mode for TTS (ducks current audio, plays, resumes) |
| `tts_output_volume` | `0.0` | Fixed volume (0.0--1.0) before announcement. 0 = disable volume control |
| `bypass_ducking` | `false` | Skip volume ducking on other speakers during TTS |
| `enable_quiet_hours` | `true` | Don't speak the alert between the two times below. The notification and the mobile push still go out |
| `quiet_start` | `23:00:00` | Start of the quiet hours |
| `quiet_end` | `07:00:00` | End of the quiet hours |

</details>

<details><summary>⑤ Agent Selection</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `use_dispatcher` | `true` | Use AI dispatcher for dynamic persona selection |
| `bypass_follow_me` | `true` | Temporarily pause notification follow-me during TTS |
| `bypass_claim_script` | `script.refcount_bypass_claim` | Script entity that registers a bypass claim |
| `bypass_release_script` | `script.refcount_bypass_release` | Script entity that releases a bypass claim |

</details>

<details><summary>⑥ Infrastructure</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `dispatcher_enabled` | `input_boolean.ai_dispatcher_enabled` | Boolean that enables the AI agent dispatcher |

</details>

## Technical Notes

- **Mode:** `queued` / `max: 5` -- multiple recovery failures can fire in quick succession
- **Triggers:** `ai_recovery_exhausted` and `ai_recovery_alert`, both with `category`, `also`, `attempts`, `grade`, `problem` and `advice` in the event data
- **One alert per cause:** a dead module can fail `tts_queue`, `services` and `status_sensors` at once. Only the first of these gets an alert; the others are listed in `also`
- **What self-repair leaves alone:** the speech queue when only the last message failed (it still runs, and a reload would drop messages held during a phone call), and Home Assistant Cloud (it also carries remote access, Alexa and Google, and reconnects by itself). It checks both again a few times before alerting. The integration of another voice engine is reloaded once, on the last try. If every message fails, `pyscript.recovery_run` with `category: tts_queue` restarts the queue by hand
- **Category filter:** Comma-separated, trimmed. Empty string = all categories pass. Matches `category` and everything in `also`
- **Presence resolution:** Iterates presence sensors in order; first `on` sensor's paired satellite is selected. If no sensor is active (or presence is down), the no-presence speaker is used when someone is home; with none available, TTS is skipped
- **Dispatcher resolution:** When enabled and `ai_dispatcher_enabled` is ON, calls `pyscript.agent_dispatch` with intent `"system recovery alert"`. Falls back to the configured Voice Assistant when dispatcher is off or resolution fails
- **LLM announcement:** `conversation.process` generates in-character alert text. Falls back to `alert_fallback_text` if the agent doesn't exist, returns nothing, or returns an error reply
- **TTS metadata:** Includes `agent_name`, `message`, `topic: "system_alert"`, and `source: "system_recovery_alert"` for downstream processing
- **All actions** use `continue_on_error: true`

## Changelog

- **v2.4.0:** Also alerts for faults that can't be repaired automatically (new trigger `ai_recovery_alert`). Notification, push and announcement say what is wrong and what to do. New template variables `evt_label`, `evt_problem`, `evt_advice`. The category filter also matches categories with the same cause. The mobile push is sent with high priority, so a sleeping Android phone gets it at once, on a channel of its own ("AI self-repair") whose sound and Do Not Disturb exception you can set on the phone. The phone confirms the arrival with the event `mobile_app_notification_received`. The speaker's volume is restored after the announcement (the input promised it, but it never happened).
- **v2.3.1:** Error replies from the agent are no longer spoken.
- **v2.3.0:** New quiet hours for the spoken alert (section 4), **on by default** (23:00-07:00). Fixed the agent lookup and the fallback text, which kept the alert silent.
- **v2.2.0:** New `no_presence_mode` input (section 2): `home` (default, previous behaviour), `always` or `never` (don't speak the alert). New `presence_down_threshold` input: `house` (default), `all`, or a typed number of this automation's own presence sensors. Replaces the old known limit that an instance could not refuse the house-wide speaker.
- **v2.1.0:** New `no_presence_speaker` input (section 2) -- when presence is down or no sensor sees anyone and someone is home, the alert is spoken on this speaker, else the house-wide `input_text.ai_no_presence_speaker`. With no speaker the alert is not spoken (persistent notification and mobile push still go out).
- **v2.0.0:** Full voice stack for TTS -- dispatcher toggle, agent selector, presence routing, follow-me bypass, speaker/volume options, LLM prompt for announcement text
- **v1.0.0:** Initial release (persistent notification + mobile push only)

## Author

**madalone**

## License

See [LICENSE](../../LICENSE) in the repository root.
