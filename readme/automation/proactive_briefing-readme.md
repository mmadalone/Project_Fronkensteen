![Proactive Briefing](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/proactive_briefing-header.jpeg)

# Proactive briefing -- universal (scheduled + presence)

Unified briefing blueprint that replaces both `proactive_briefing_morning` and `proactive_briefing_slot`. Each instance is a user-scheduled briefing with a custom label, fully self-contained. Supports scheduled time triggers (weekday/weekend), presence-based triggers, manual dashboard triggers, and self-resetting delivery flags. Includes a volume of its own for each briefing, media player pause/resume, dispatcher toggle, and custom LLM prompt with context injection.

## How It Works

```
┌──────────────┐ ┌──────────────┐ ┌──────────────┐ ┌──────────┐ ┌──────────┐
│ Scheduled    │ │ Weekend      │ │ Presence     │ │ Manual   │ │ Reset    │
│ time         │ │ time         │ │ sensor ON    │ │ toggle   │ │ flag     │
└──────┬───────┘ └──────┬───────┘ └──────┬───────┘ └────┬─────┘ └────┬─────┘
       └──────┬─────────┘────────────────┘───────────────┘            │
              │                                                       │
              ▼                                                       ▼
┌─────────────────────────────────┐                    ┌──────────────────────┐
│ Conditions                      │                    │ Turn OFF delivered   │
│ • Kill switch ON                │                    │ flag → stop          │
│ • Delivered flag OFF            │                    └──────────────────────┘
│ • Scheduled time toggle gate    │
│ • Day-of-week + weekend mode    │
│ • Hard window (presence only)   │
│ • Identity confidence >= min    │
│ • Person suppression gate       │
│ • Privacy gate                  │
└───────────────┬─────────────────┘
                │
                ▼
┌─────────────────────────────────┐
│ Auto-reset manual trigger       │
│ Pause configured players        │
│ Opening tune (optional)         │
└───────────────┬─────────────────┘
                │
                ▼
┌─────────────────────────────────┐
│ pyscript.proactive_briefing_now │
│ (sections, prompt, context,     │
│  dispatcher, pipeline, volume)  │
└───────────────┬─────────────────┘
                │
                ▼
┌─────────────────────────────────┐
│ Set delivered flag              │
│ Wait for the end of the speech  │
│ Resume paused players           │
│ Set fixed volume (if used)      │
└─────────────────────────────────┘
```

## Features

- 5 trigger types: scheduled time, weekend time, presence sensors, manual toggle, flag self-reset
- Self-resetting delivery flag prevents repeat delivery (resets at configurable time)
- Weekend mode: same as weekdays, disabled on weekends, or use weekend profile with separate time
- Day-of-week gating (manual trigger bypasses)
- Hard window safety net for presence triggers (configurable start/end times)
- Identity confidence threshold gate
- Person suppression: block briefing when specific persons are home
- Configurable briefing sections (CSV): greeting, weather, calendar, email, schedule, household, memory, projects, media_today/tomorrow/weekly
- Custom LLM briefing prompt with `{content}`, `{context}`, and `{framing}` placeholders
- Jinja2 context template injection evaluated by HA before passing to pyscript
- Download window control: since midnight or rolling 24 hours
- A volume of its own per briefing; the speaker gets its old volume back when the speech has ended
- Media player pause/resume around briefing delivery
- Agent dispatcher toggle with manual pipeline fallback
- Privacy gate with tiered suppression
- Per-instance delivered flag for multi-briefing setups (morning/afternoon/evening)

## Prerequisites

- Home Assistant 2025.7.0+
- Pyscript integration with `proactive_briefing_now`, `duck_manager_update_snapshot` services
- Kill switch helper (`input_boolean`)
- Delivered flag helper (`input_boolean`) per instance
- Optional: presence sensors, manual trigger boolean, identity confidence sensor

## Installation

1. Copy `proactive_briefing.yaml` to `config/blueprints/automation/madalone/`
2. Create per-instance helpers (delivered flags, kill switch)
3. Create automation instances: **Settings -> Automations -> Create -> Use Blueprint**

## Configuration

<details>
<summary><strong>① Schedule & triggers</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `briefing_label` | `briefing` | Free-text name for dedup, whisper, and logging |
| `enable_scheduled_time` | `true` | Toggle the scheduled time trigger |
| `scheduled_time` | `07:30:00` | Primary time trigger |
| `presence_sensors` | `[]` | Presence-based trigger sensors |
| `manual_trigger` | `[]` | input_boolean for voice/dashboard trigger; switches itself off again. Empty = disabled |
| `run_days` | All days | Day-of-week gate |
| `weekend_mode` | `same_as_weekdays` | same / disabled / use_weekend_profile |
| `weekend_days` | `sat, sun` | Days considered weekend |
| `weekend_scheduled_time` | `09:00:00` | Weekend time trigger |
| `hard_window_start` | `05:00:00` | Safety net start (presence only) |
| `hard_window_end` | `23:00:00` | Safety net end (presence only) |

</details>

<details>
<summary><strong>② Identity & presence gate</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `identity_sensor` | *(empty)* | Identity confidence sensor |
| `min_confidence` | `50` | Minimum confidence to deliver (pts) |
| `suppress_persons` | `[]` | Person entities -- suppress if ANY are home |
| `suppress_persons_enabled` | `false` | Toggle person suppression gate |

</details>

<details>
<summary><strong>③ Delivery control</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `kill_switch` | *(empty)* | Master enable/disable toggle |
| `notification_master_gate` | `input_boolean.ai_notifications_master_enabled` | Global notification gate -- suppresses when OFF |
| `delivered_flag` | *(empty)* | Per-instance delivery flag (auto-resets) |
| `reset_time` | `00:01:00` | Time to self-reset delivered flag |

</details>

<details>
<summary><strong>④ Content configuration</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `sections` | `greeting,weather,calendar,email,schedule,household,memory,projects,media_today` | Enabled sections (CSV) |
| `household_entities` | *(empty)* | Entity IDs for household section (CSV) |
| `briefing_prompt` | *(see default)* | LLM prompt with `{content}`, `{framing}`, `{context}` placeholders. Default instructs agent to deliver conversationally and mention every item |
| `context_template` | *(empty)* | Jinja2 template injected into `{context}` |
| `download_window` | `since_midnight` | Radarr/Sonarr window: since_midnight / rolling_24h |

</details>

<details>
<summary><strong>⑤ Volume & media</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `output_speaker` | *(empty)* | TTS target (empty = auto follow presence) |
| `tts_volume` | `0.0` | Briefing volume. The speaker gets its old volume back afterwards (0 = the speaker's own volume) |
| `tts_volume_restore` | `0.0` | Fixed volume afterwards, instead of the old one (0 = back to the old volume). Needs `output_speaker` |
| `volume_restore_delay` | `5` | Seconds between the end of the briefing and resuming players / setting the fixed volume |
| `use_duck_guard` | `true` | Tell the duck manager about the fixed volume set afterwards |
| `pause_players` | `[]` | Media players to pause/resume around briefing |
| `morning_starts_at` | `05:00:00` | Time when morning tone block begins. 00:00 = use global helper |
| `afternoon_starts_at` | `12:00:00` | Time when afternoon tone block begins. 00:00 = use global helper |
| `evening_starts_at` | `17:00:00` | Time when evening tone block begins. 00:00 = use global helper |
| `bypass_ducking` | `false` | When true, TTS plays without volume ducking |

</details>

<details>
<summary><strong>⑥ Briefing music</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `enable_briefing_music` | `false` | Play the dispatched agent's theme before TTS |
| `briefing_music_agent` | *(empty)* | Which agent's theme to use (empty = dispatched agent) |
| `briefing_music_content_type` | `theme` | theme (agent intro) or chime (short cue) |
| `compose_briefing_if_missing` | `true` | Generate a theme via FluidSynth if not in library |
| `briefing_library_id_override` | *(empty)* | Play a specific composition by library ID |
| `briefing_music_volume` | `0.0` | Volume for the opening tune, put back afterwards (0 = same as the briefing volume) |
| `briefing_delay_after` | `5` | Seconds between the start of the tune and preparing the briefing; at least the length of the tune |
| `briefing_fallback_media_url` | *(empty)* | Audio URL to play if no tune is found or composed |

</details>

<details>
<summary><strong>⑦ Infrastructure</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `use_dispatcher` | `true` | Use agent dispatcher for persona selection |
| `conversation_agent` | `Rick` | Pipeline when dispatcher is disabled |
| `ducking_flag` | `sensor.ai_ducking_flag` | Ducking active flag |
| `duck_guard_enabled` | `input_boolean.ai_duck_guard_enabled` | Duck guard system toggle |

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

## Technical Notes

- **Mode:** `single` / `max_exceeded: silent`
- Reset trigger bypasses all conditions via per-condition OR gates
- Manual trigger is switched off again after 1 second
- On a Sonos the volume goes along with the announcement, so the speaker's own volume never changes; other speakers are set and put back (by the TTS queue for the speech, by the blueprint for the tune)
- After queueing, the run waits for its own `tts_queue_item_completed` event (at most 60 s + 1 s per 8 characters) before it resumes players
- Duck guard snapshot updates only fire when ducking is actively in progress
- Pyscript call uses `continue_on_error: true`; failure is logged to logbook
- Context template is evaluated as Jinja2 by HA before being passed to pyscript
- Privacy gate evaluates per-automation override via `input_select.ai_privacy_gate_proactive_briefing`

## Changelog

- **v1.1:** Briefing volume passed along with the speech instead of changing the speaker; players resume and the fixed volume is set only after the speech has ended; the opening tune follows the briefing volume and its fallback URL works; a library ID for the tune no longer stops the briefing; empty `manual_trigger` works and the manual trigger resets itself. Needs Home Assistant 2025.7.0
- **v1:** Merge of morning + slot blueprints into universal design

## Author

**madalone**

## License

See repository for license details.
