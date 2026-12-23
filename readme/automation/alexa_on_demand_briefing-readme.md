![Alexa On-Demand Briefing](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/alexa_on_demand_briefing-header.jpeg)

# Alexa On-Demand Briefing

Thin orchestration layer triggered by Alexa-exposed `input_boolean` entities. Two voice commands ("Alexa, turn on Briefing" / "Alexa, turn on Mail Status") toggle the trigger booleans; the blueprint auto-resets them, determines content mode, works out which Echo you spoke to and plays in its room (optional), manages follow-me refcount bypass, and hands off to `pyscript.proactive_briefing_now` for TTS delivery. Deliberately minimal -- pyscript handles TTS routing, agent selection, ducking, and volume internally.

## How It Works

```
"Alexa, turn on Briefing"         "Alexa, turn on Mail Status"
        |                                   |
        v                                   v
+------------------+               +------------------+
| input_boolean ON |               | input_boolean ON |
+------------------+               +------------------+
        |                                   |
        +-----------------------------------+
                        |
                        v
               +-----------------+
               | Privacy gate    |
               +-----------------+
                        |
                        v
               +-----------------+
               | Auto-off trigger|
               | boolean         |
               +-----------------+
                        |
                        v
               +-----------------+
               | Person home     |
               | gate (optional) |
               +-----------------+
                        |
                        v
               +-----------------+
               | Which Echo?     |
               | (optional)      |
               +-----------------+
                        |
                        v
               +-----------------+
               | Claim follow-me |
               | bypass (if ON)  |
               +-----------------+
                        |
                        v
      +--------------------------------------+
      | pyscript.proactive_briefing_now      |
      | (sections, prompt, speaker, volume)  |
      +--------------------------------------+
                        |
                        v
               +-----------------+
               | Release follow- |
               | me bypass       |
               +-----------------+
```

## Features

- Two content modes: full briefing (configurable sections) or mail-only status
- Auto-off trigger booleans to prevent stuck-ON state
- Configurable briefing sections (CSV): greeting, weather, calendar, email, schedule, household, memory, media_today, media_tomorrow, media_weekly
- Custom LLM prompt override with `{content}` and `{context}` placeholders
- Jinja2 context template injection evaluated by HA before passing to pyscript
- Household entity monitoring (CSV entity IDs)
- Plays in the room of the Echo you spoke to (v2, optional): an Echo → speaker list (picked from dropdowns, needs Home Assistant 2025.7) or same-HA-area match, using Alexa Media Player's `last_called`
- Presence-based routing with follow-me bypass via refcount scripts
- Agent dispatcher toggle with manual pipeline fallback
- Optional person-home gate with multi-person support
- Privacy gate with tiered suppression (T1/T2/T3) and per-automation overrides

## Prerequisites

- Home Assistant 2024.10.0+
- Two Alexa-exposed `input_boolean` entities (briefing trigger and mail status trigger)
- `pyscript/proactive_briefing.py` (briefing delivery)
- Refcount bypass scripts (for follow-me bypass)
- For Echo-room routing (optional): the Alexa Media Player custom integration (HACS), which provides `last_called`; for the area match, areas set in Home Assistant on the Echoes and on the speakers. Without Alexa Media the wait times out and presence applies.
- Privacy gate helpers (if privacy gating enabled)

## Installation

1. Copy `alexa_on_demand_briefing.yaml` to `config/blueprints/automation/madalone/`
2. Create automation: **Settings -> Automations -> Create -> Use Blueprint**

## Configuration

<details><summary>① Trigger & Content</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `trigger_briefing` | _(required)_ | Alexa-exposed input_boolean for full briefing |
| `trigger_mail_status` | _(required)_ | Alexa-exposed input_boolean for mail-only briefing |
| `briefing_sections` | `greeting,weather,calendar,email,schedule,household,memory` | Comma-separated sections for full briefing |
| `mail_prompt` | `Summarize my current email status concisely.` | LLM prompt for mail status mode |
| `briefing_prompt` | _(see default)_ | LLM prompt with `{content}`, `{framing}`, `{context}` placeholders. Default instructs agent to deliver conversationally and mention every item |
| `context_template` | _(empty)_ | Jinja2 template evaluated before passing to pyscript |
| `household_entities` | _(empty)_ | CSV entity IDs for household section |

</details>

<details><summary>② Delivery</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `echo_map` (Alexa device → speaker list) | _(empty list)_ | A list you fill in from dropdowns. Each row is an Echo (the dropdown only shows Alexa Media Player devices) and a speaker (any `media_player`), e.g. `media_player.kitchen_echo` → `media_player.kitchen_speaker`. Rows show friendly names and can be added, edited, deleted and reordered. When the Echo you spoke to has a row and its speaker is available, the briefing plays there. Overrides the area match. A mapped speaker that is unavailable or doesn't exist is skipped. Needs Home Assistant 2025.7. |
| `echo_area_routing` | `false` | When on, plays on the first available speaker in the same Home Assistant area as the Echo you spoke to, picked from `echo_speakers`. The Echo → speaker list overrides it. |
| `echo_speakers` | _(empty)_ | Speakers the area match may pick from. Empty = the TTS queue's speakers (`sensor.ai_tts_speaker_map`). |
| `echo_wait_seconds` | `8` (0-15) | How long to wait for Alexa Media Player to report which Echo you spoke to before falling back to presence. 0 = don't wait. Only used when the speaker list has rows or the area match is on. A trigger that doesn't come from Alexa (dashboard button, another automation) also waits this long, and if someone spoke to an Echo in the 6 seconds before it, the briefing plays in that Echo's room. |
| `fallback_speaker` | _(empty)_ | Optional. Plays here when the Echo gives no speaker and presence finds nobody or is down; also used with Bypass follow-me. Empty = the house no-presence speaker |
| `tts_volume` | `0.0` | Volume for TTS delivery; the speaker gets its old volume back afterwards. 0 = the speaker's own volume |
| `morning_starts_at` | `05:00:00` | Time when morning tone block begins. 00:00 = use global helper |
| `afternoon_starts_at` | `12:00:00` | Time when afternoon tone block begins. 00:00 = use global helper |
| `evening_starts_at` | `17:00:00` | Time when evening tone block begins. 00:00 = use global helper |
| `bypass_ducking` | `false` | When true, TTS plays without volume ducking |

</details>

<details><summary>③ Bypass Toggles</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `bypass_dispatcher` | `false` | Skip agent dispatcher; use manual pipeline |
| `bypass_follow_me` | `false` | Skip the Echo lookup and presence routing; always play on the fallback speaker (set one in ② Delivery) |
| `bypass_claim_script` | `script.refcount_bypass_claim` | Refcount bypass claim script |
| `bypass_release_script` | `script.refcount_bypass_release` | Refcount bypass release script |

</details>

<details><summary>④ Infrastructure</summary>

| Input | Default | Description |
|-------|---------|-------------|
| `use_dispatcher` | `true` | Use agent dispatcher for persona selection |
| `conversation_agent` | `Rick` | Pipeline used when dispatcher is disabled |
| `person_required` | `false` | Only deliver if at least one listed person is home |
| `persons` | `[]` | Person entities for the person-home gate |
| `privacy_tier` | `t2` | Privacy gate tier (off/t1/t2/t3) |
| `privacy_gate_enabled` | `input_boolean.ai_privacy_gate_enabled` | Privacy gate toggle |
| `privacy_gate_mode` | `input_select.ai_privacy_gate_mode` | Privacy gate mode selector |
| `privacy_gate_person` | _(empty)_ | Person entity for tier suppression lookups |

</details>

## Technical Notes

- **Mode:** `queued` (max 3, silent on exceeded) -- handles rapid Alexa toggles gracefully
- **Content mode detection:** Uses `trigger.id` to determine briefing vs. mail mode
- **Briefing label:** Automatically set to `mail_status`, `morning`, `afternoon`, or `evening` based on trigger and time of day
- **Dispatcher bypass:** Both `bypass_dispatcher` and `use_dispatcher` inputs are combined -- bypass overrides dispatcher even when enabled
- **Where it plays (v2):** Bypass follow-me ON with a fallback speaker set -> the fallback speaker; else the Echo's speaker (Echo → speaker list, then area match); else the TTS queue's presence routing; when presence finds nobody or is down -> the instance's fallback speaker, else the house no-presence speaker. The blueprint passes `fallback_speaker` to `pyscript.proactive_briefing_now`.
- **Which Echo:** Alexa Media Player's `last_called`, and only a request made within about 6 seconds before the trigger counts; if two Echoes qualify, the newest wins. Alexa Media can report a few seconds late, so if no fresh request is known yet the automation waits up to `echo_wait_seconds`, then falls back to presence. Echo routing only runs when the speaker list has rows or the area match is on. Same logic as Alexa Presence-Aware Radio v7.
- **Follow-me bypass:** Uses refcount claim/release pattern to prevent stuck bypass states when multiple automations share the toggle
- **Error handling:** `continue_on_error: true` on pyscript calls and bypass operations

## Changelog

- **v2 (2026-12-10):** Plays in the room of the Echo you spoke to: an optional Echo → speaker list (`echo_map`, filled in from dropdowns; the blueprint now needs Home Assistant 2025.7, `min_version: 2025.7.0`), `echo_area_routing` with `echo_speakers`, and `echo_wait_seconds` (default 8). **Behaviour change:** `fallback_speaker` is now also used when presence finds nobody or is down (before v2 it was only used with Bypass follow-me, although its description said otherwise), and it is now optional (empty = the house no-presence speaker). Instances that set a fallback speaker will now hear the briefing there when nobody is detected, instead of at the house no-presence speaker or default speaker.
- **v1:** Initial version

## Author

**madalone**

## License

See repository for license details.
