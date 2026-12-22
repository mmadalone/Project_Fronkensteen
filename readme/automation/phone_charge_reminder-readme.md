![Charge reminder -- persona-aware battery nudges](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/phone_charge_reminder-header.jpeg)

# Charge reminder -- persona-aware battery nudges

Escalating TTS reminders when a device's battery drops below configurable thresholds. Works with any device that has a battery sensor and charging binary sensor -- phones, remotes, tablets, etc. Supports three delivery styles -- prompt (LLM-generated, persona-aware), factual (static, no LLM), or silent (no TTS). Congratulates on plug-in when battery was low. Each escalation tier (low, critical, urgent) has its own editable prompt/factual message, reminder count, and inter-reminder delay.

## How It Works

```
┌───────────────┐ ┌─────────────────┐ ┌──────────────────┐
│ Low battery   │ │ Critical battery│ │ Urgent battery   │
│ (< 20%)       │ │ (< 10%)         │ │ (< 5%)           │
└──────┬────────┘ └───────┬─────────┘ └────────┬─────────┘
       └──────────┬───────┘─────────────────────┘
                  │
┌─────────────────┴──────────────────┐  ┌──────────────┐
│  Conditions                        │  │ Plugged in   │
│  • Style != silent                 │  │ trigger      │
│  • Presence check (if configured)  │  └──────┬───────┘
│  • Privacy gate                    │         │
└─────────────────┬──────────────────┘         │
                  │                            │
                  ▼                            ▼
┌─────────────────────────────────┐  ┌─────────────────────┐
│ Bypass save (follow-me/duck)   │  │ Congrats TTS        │
│ Agent dispatch or manual       │  │ (if battery < low)  │
│ Tier-specific reminder loop    │  └─────────────────────┘
│  ├─ LLM prompt OR factual msg  │
│  ├─ Satellite > Player > Queue │  ┌─────────────────────┐
│  └─ Inter-tier delay           │  ┌─────────────────────────┐
│ Bypass restore                 │  │ Fully charged / ceiling │
└─────────────────────────────────┘  │ → switch off (always)   │
                                     │ → TTS (if gates pass)   │
┌─────────────────────────────────┐  └─────────────────────────┘
│ Charge resume (floor)          │
│ → switch on (always)           │
│ → TTS (if enabled + gates)     │
└─────────────────────────────────┘
```

## Features

- Three escalation tiers: casual (low), critical, urgent -- each with configurable thresholds
- Three delivery styles: prompt (LLM persona), factual (static), silent (no TTS)
- Per-tier configurable prompts, factual messages, and reminder counts
- **Generic device support** -- configurable `device_name` input and `{device}` placeholder in prompts
- Congratulation message when device is plugged in while battery was low
- Optional "fully charged" announcement at 100% while still charging
- **Charge control** -- optional wireless charging switch with configurable ceiling and resume floor for battery preservation. Switch actions always fire; TTS announcements respect all gates.
- Agent dispatcher support with manual pipeline fallback
- **Pluggable delivery backend** (v10) -- choose how announcements are delivered: `pyscript_queue` (Project Fronkensteen TTS queue with Assist Satellite > media player > queue cascade), `tts_speak` (generic HA `tts.speak`), `assist_satellite` (announce only), or `notify` (text-only push)
- **Pickable HA Cloud voice** (v12) -- choose a specific Azure neural voice (+ paired language) for the `tts_speak` backend
- Configurable TTS volume with automatic save/restore
- Follow-me bypass via refcount system
- Ducking bypass with save/restore
- Presence sensor gating (suppress when nobody home)
- Privacy gate with per-person tier suppression
- HA restart catch-up check
- `{battery}` and `{device}` placeholders in all prompts and messages

## Prerequisites

- Home Assistant 2024.10.0+
- Battery level sensor (device_class: battery)
- Charging state binary sensor
- A delivery target matching your chosen `delivery_backend`: pyscript `tts_queue_speak` (for `pyscript_queue`), a `tts` engine + media player (for `tts_speak`), an Assist Satellite (for `assist_satellite`), or a notify service (for `notify`)
- Pyscript `agent_dispatch` service (only for `prompt` delivery style with the dispatcher)
- Optional: Assist Satellite for satellite-based announcements
- Optional: Refcount bypass scripts for follow-me management

## Installation

1. Copy `phone_charge_reminder.yaml` to `config/blueprints/automation/madalone/`
2. Create automation: **Settings -> Automations -> Create -> Use Blueprint**

## Configuration

<details>
<summary><strong>① Device</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `device_name` | `phone` | Name of the device (e.g., "phone", "remote control", "tablet"). Used in prompts and dispatcher intent. Use `{device}` in custom prompts. |
| `battery_sensor` | *(required)* | Battery level sensor (device_class: battery) |
| `charging_sensor` | *(required)* | Binary sensor for charging state (on = charging) |

</details>

<details>
<summary><strong>② Thresholds & messages</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `low_threshold` | `20` | Low tier threshold (%) |
| `low_reminder_count` | `2` | Number of low-tier reminders (30 min apart) |
| `low_prompt` | *(casual LLM prompt)* | LLM prompt for low tier |
| `low_factual` | `{device} battery at {battery}%...` | Static message for low tier |
| `critical_threshold` | `10` | Critical tier threshold (%) |
| `critical_reminder_count` | `2` | Number of critical reminders (15 min apart) |
| `critical_prompt` | *(urgent LLM prompt)* | LLM prompt for critical tier |
| `critical_factual` | `{battery}% battery. This is not a drill...` | Static message for critical tier |
| `urgent_threshold` | `5` | Urgent tier threshold (%) |
| `urgent_reminder_count` | `2` | Number of urgent reminders (5 min apart) |
| `urgent_prompt` | *(emergency LLM prompt)* | LLM prompt for urgent tier |
| `urgent_factual` | `{battery}%! Your {device} is about to die!...` | Static message for urgent tier |

</details>

<details>
<summary><strong>③ Agent & delivery</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `use_dispatcher` | `true` | Use AI dispatcher for persona selection |
| `conversation_agent` | `Rick` | Voice Assistant pipeline when dispatcher is disabled |
| `style` | `prompt` | Delivery style: prompt / factual / silent |
| `congrats_prompt` | *(playful LLM prompt)* | LLM prompt for plug-in congratulation |
| `congrats_factual` | `Good call plugging that in...` | Static plug-in congratulation text |

</details>

<details>
<summary><strong>④ TTS & speaker output</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `delivery_backend` | `pyscript_queue` | How announcements are delivered: `pyscript_queue` (PF TTS queue cascade), `tts_speak` (generic HA `tts.speak`), `assist_satellite` (announce only), `notify` (text-only). |
| `satellite_entity` | *(empty)* | Assist Satellite for announcements (priority over media player). Used by `pyscript_queue` and `assist_satellite`. |
| `message_max_age` | `house` | "Too old after": an announcement that had to wait longer, for example during a phone call, is dropped. `house` = `input_number.ai_tts_max_age_minutes` (alerts never), `0` = never, or a number of minutes. Used by `pyscript_queue` |
| `tts_output_player` | *(empty)* | Media player for TTS. Used by `pyscript_queue` and `tts_speak`. |
| `tts_engine` | *(empty)* | TTS engine entity (e.g. `tts.home_assistant_cloud`, `tts.piper`). Used by the `tts_speak` backend. |
| `tts_voice` | *(empty)* | **(v12)** HA Cloud / Azure neural voice for the `tts_speak` backend. Pick a common voice or type any full `…Neural` ID (add a style with `\|\|`, e.g. `AriaNeural\|\|cheerful`). Blank = engine default. Cloud-only; ignored by other engines/backends. |
| `tts_voice_language` | *(empty)* | **(v12)** Language code paired with `tts_voice` (e.g. `en-US`, `es-ES`, `ca-ES`). Required for non-English voices — HA Cloud otherwise silently falls back to its default-language voice. Blank = engine default. |
| `notify_service` | *(empty)* | Notify service name (e.g. `notify.mobile_app_pixel`). Used by the `notify` backend. |
| `tts_volume` | `0.0` | TTS volume (0 = don't change). The previous volume is restored a few seconds after the reminder. Used by the `pyscript_queue` backend. |
| `bypass_ducking` | `false` | Skip volume ducking on other speakers during TTS. Used by the `pyscript_queue` backend. |

</details>

<details>
<summary><strong>⑤ Quiet hours & DND</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `dnd_sensor` | *(empty)* | Phone DND sensor -- suppresses when not "off" or "unavailable" |
| `enable_quiet_hours` | `false` | Enable time-based quiet window |
| `quiet_start` | `23:00:00` | Quiet hours start time |
| `quiet_end` | `07:00:00` | Quiet hours end time |

</details>

<details>
<summary><strong>⑥ Features & presence</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `enable_congrats` | `true` | Congratulate when phone is plugged in while battery was low |
| `enable_fully_charged` | `true` | Announce when battery reaches 100% while charging |
| `fully_charged_prompt` | *(friendly LLM prompt)* | LLM prompt for fully charged announcement |
| `fully_charged_factual` | `{device} is fully charged...` | Static fully charged message |
| `presence_sensor` | *(empty)* | Binary sensor for occupancy (suppress TTS when off) |

</details>

<details>
<summary><strong>⑦ Bypass controls</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `bypass_follow_me` | `true` | Pause follow-me during reminder sequence |
| `bypass_claim_script` | `script.refcount_bypass_claim` | Refcount claim script |
| `bypass_release_script` | `script.refcount_bypass_release` | Refcount release script |

</details>

<details>
<summary><strong>⑧ Privacy</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `privacy_tier` | `t2` | Privacy gate tier (off/t1/t2/t3) |
| `privacy_gate_enabled` | `input_boolean.ai_privacy_gate_enabled` | Privacy gate system toggle |
| `privacy_gate_mode` | `input_select.ai_privacy_gate_mode` | Privacy gate behavior |
| `privacy_gate_person` | `person.miquel` | Person entity for tier suppression |

</details>

<details>
<summary><strong>⑨ Infrastructure</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `dispatcher_enabled` | `input_boolean.ai_dispatcher_enabled` | Dispatcher system toggle |

</details>

<details>
<summary><strong>⑩ Charge control</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `charge_control_switch` | *(empty)* | Switch entity for wireless charging (e.g., `switch.remote_3_wireless_charging`). Leave empty to disable. |
| `full_charge_threshold` | `100` | Battery % at which charging is disabled. Set to 100 for phones, 80 for battery preservation. |
| `charge_resume_threshold` | `60` | Battery % at which charging is re-enabled. |
| `charge_limit_prompt` | *(informative LLM prompt)* | LLM prompt when charge limit is reached. Placeholders: `{battery}`, `{device}`, `{full_charge_threshold}`. |
| `charge_limit_factual` | `{device} at {battery}%...` | Static message when charge limit is reached. |
| `enable_charge_resumed` | `false` | Announce when battery drops below resume threshold and charging restarts. |
| `charge_resumed_prompt` | *(informative LLM prompt)* | LLM prompt when charging resumes. Placeholders: `{battery}`, `{device}`, `{charge_resume_threshold}`. |
| `charge_resumed_factual` | `{device} at {battery}%...` | Static message when charging resumes. |

</details>

## Technical Notes

- **Mode:** `restart` / `max_exceeded: silent`
- Reminder loops stop early if the device is plugged in (charging sensor checked each iteration)
- Inter-reminder delays: low = 30 min, critical = 15 min, urgent = 5 min
- LLM failures fall back to factual messages automatically
- TTS delivery is chosen by `delivery_backend`. The `pyscript_queue` backend (default) uses a 3-tier priority: satellite announce > explicit player > default queue. The `tts_speak` backend calls `tts.speak` directly; when a `tts_voice` is set it rides in `tts.speak` `options.voice` (with `language` when `tts_voice_language` is also set), and `options` is attached **only** when a voice is set so non-cloud engines never receive an unsupported option.
- HA restart trigger performs a catch-up battery check
- Fully charged trigger fires when battery crosses above 99
- **Charge control switch actions (turn_off/turn_on) always execute** regardless of delivery style, quiet hours, DND, presence, or privacy. TTS announcements for these events still respect all gates.
- Charge ceiling uses a template trigger (`>=`) so it fires at exactly the configured threshold, not 1% above it
- When `full_charge_threshold` is 100 (default), the fully-charged handler manages the switch. When < 100, the dedicated charge-ceiling handler takes over.

## Changelog

- **v14:** New input `message_max_age` ("Too old after"): what had to wait too long during a phone call is dropped.
- **v13:** Error replies from the agent are no longer spoken. The speaker's volume is restored after the reminder; the input promised it, but it never happened.
- **v12:** The `tts_speak` delivery backend can now use a specific HA Cloud (Azure neural) voice. New inputs `tts_voice` (a dropdown of common en-US/es-ES/ca-ES voices that also accepts any custom Azure ID, e.g. `AriaNeural||cheerful`) and `tts_voice_language` (the paired language code, required for non-English voices). The voice rides in `tts.speak` `options.voice`; `options` is attached only when a voice is set, so non-cloud engines and existing instances are unaffected.
- **v11:** New `congrats_cooldown_minutes` slider (5--120 min, default 30). The plug-in celebration is gated by how long the device was unplugged, so rapid re-plugs at low battery no longer spam congratulations.
- **v10:** Pluggable `delivery_backend` selector -- `pyscript_queue` (default, current behavior), `tts_speak` (generic HA `tts.speak`), `assist_satellite`, or `notify` (text-only). New `tts_engine` and `notify_service` inputs support the new backends. Existing instances keep their exact behavior (default `pyscript_queue`).
- **v9:** Charge control switch input now accepts multiple entities -- the same ceiling/resume logic is applied to every selected switch in lockstep. Handles both list and legacy single-string values, so pre-v9 instances keep working.
- **v8:** Charge control fixes -- switch actions bypass all TTS gates (always fire); TTS announcements for charge events respect all gates. Switch.turn_off at 100% no longer gated behind "Announce fully charged" toggle. Charge ceiling trigger uses `>=` for exact threshold match. Charge resume only fires when the switch is currently OFF, preventing false announcements from normal battery drain while undocked.
- **v7:** Charge control -- optional wireless charging switch with configurable ceiling and resume floor for battery preservation. Separate prompt/factual pairs for charge limit and charge resumed events.
- **v6:** Generic device support -- new `device_name` input and `{device}` placeholder. Works with phones, remotes, tablets, etc. Backwards compatible (defaults to "phone").
- **v5:** Quiet hours & DND -- optional time-based quiet window and DND sensor gate
- **v4:** Optional "fully charged" TTS announcement at 100% while charging
- **v3:** Per-tier prompts and factual messages, reminder count with repeat loops, bypass follow-me and ducking, mode restart
- **v2:** Dispatcher support, conversation-agent selector, editable prompts, presence sensor
- **v1:** Initial blueprint -- replaces package `ai_phone_charge_reminder.yaml`

## Author

**madalone**

## License

See repository for license details.
