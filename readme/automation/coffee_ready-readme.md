# Coffee Ready

Switches the coffee machine on at a set time and tells you when the coffee is done: on the speaker in the room you're in, on your phone, or both. A coffee that is done during quiet hours can wait until they end. Afterwards it can switch the machine off by itself, and it can run your scripts first, for example to wake speakers that go to standby.

## How It Works

```
Switch-on time ──► day, people, "already on" checks ──► plug on ──► scripts (⑨, optional)

Brewing sensor on → off
        │
        ▼
  scope + cooldown ──► quiet hours?
                          │ no ───────────────────────────┐
                          │ yes                           │
                          ├─ push only / nothing          │
                          └─ wait until quiet hours end   │
                             (push now, later or never)   │
                                        │                 │
                                        ▼                 ▼
                     room you're in → scripts (⑨, optional, waited for)
                                    → voice → line → speech + push
```

## Features

- Scheduled switch-on per weekday, optionally only when somebody is home
- Announces every brew, or only the ones after the scheduled switch-on
- Presence routing (first active sensor wins), then the no-presence speaker, then a push
- A line by one of your assistants, or fixed text; fixed text is also the fallback when the LLM fails
- Quiet hours: push only, nothing, or **wait and say it when quiet hours end**
- Cooldown, phone push with its own text
- **Switch off afterwards:** 1 to 60 minutes after the coffee is done, never in the middle of heating
- **Script first:** runs your scripts (e.g. a power cycle of sleeping speakers) before the announcement, which waits for them, at the scheduled switch-on, or both

## Prerequisites

- Home Assistant 2024.10.0+
- A switch or smart plug for the coffee machine
- A **brewing** `binary_sensor` that is on while a brew is running. With a power-measuring plug: a template sensor "power above N watts" with `delay_on` (longer than a keep-warm burst) and a short `delay_off`
- For the TTS queue and the assistant's line: `pyscript/tts_queue.py`, `pyscript/agent_dispatcher.py`

## Installation

1. Copy `coffee_ready.yaml` to `config/blueprints/automation/madalone/`
2. Create automation: **Settings -> Automations -> Create -> Use Blueprint**

## Configuration

<details>
<summary><strong>Section 1 -- Schedule</strong></summary>

| Input | Default | Description |
|---|---|---|
| `coffee_switch` | _(required)_ | The switch or plug of the machine |
| `schedule_enabled` | `true` | Off = only announce |
| `schedule_time` / `schedule_weekdays` | `06:45` / Mon-Fri | When to switch on |
| `required_persons` | `[]` | Skip the switch-on when none of them is home |
| `skip_if_on` | `false` | Skip when it's already on |
| `enable_toggle` | _(empty)_ | `input_boolean` that switches the whole automation |

</details>

<details>
<summary><strong>Section 2 -- Brew detection</strong></summary>

| Input | Default | Description |
|---|---|---|
| `brew_sensor` | _(required)_ | Brewing sensor; on → off means done |
| `announce_scope` | `every` | Every brew, or only within a window after the scheduled switch-on |
| `scheduled_window_minutes` | `120` | That window |

</details>

<details>
<summary><strong>Sections 3 to 6 -- Room, line, speech, push</strong></summary>

| Input | Default | Description |
|---|---|---|
| `presence_sensors` / `target_satellites` | `[]` | Paired lists: sensor N → speaker N |
| `no_presence_speaker`, `no_presence_mode`, `presence_down_threshold` | | As in `notification_follow_me` |
| `message_mode` | `llm` | Assistant's line or fixed text |
| `voice_assistant` | _(empty)_ | Pipeline whose agent writes and whose voice speaks the line |
| `llm_prompt`, `fixed_message` | | Texts. Tokens: `{time}` `{minutes}` `{room}` `{speaker}` `{persona}` |
| `tts_priority`, `tts_volume`, `restore_volume` | `2`, `0`, | Speech queue settings. Volume 0 = leave it alone |
| `message_max_age` | `5` | "Too old after": dropped when it had to wait longer during a phone call |
| `notify_service`, `push_mode`, `push_title`, `push_message`, `push_data` | | Phone push. `{spoken}` in the text is the line that was spoken |

</details>

<details open>
<summary><strong>Section 7 -- Quiet hours & cooldown</strong></summary>

| Input | Default | Description |
|---|---|---|
| `quiet_enabled`, `quiet_start`, `quiet_end` | `false`, `23:00`, `07:00` | Quiet hours, also past midnight |
| `quiet_action` | `push_only` | `push_only`, `silent`, or `speak_later`: wait, and say it when quiet hours end |
| `quiet_push` | `now` | While waiting: push right `now`, `with_speech`, or `none` |
| `quiet_max_wait` | `60` | Minutes. A coffee that would have to wait longer isn't announced any more |
| `quiet_too_long` | `push_only` | What to do with such a coffee: `push_only` (when it's done) or `silent` |
| `late_prompt`, `late_fixed_message` | | Texts for an announcement that had to wait. `{time}` is when the coffee was done, `{minutes}` how long ago |
| `cooldown_minutes`, `cooldown_helper` | `0`, _(empty)_ | Minimum time between announcements |

</details>

<details open>
<summary><strong>Section 8 -- Switch off afterwards</strong></summary>

| Input | Default | Description |
|---|---|---|
| `auto_off_enabled` | `false` | Switch `coffee_switch` off some time after a coffee is done |
| `auto_off_minutes` | `45` | 1 to 60. Longer than the machine keeps the coffee warm, see below |
| `auto_off_scope` | `every` | After every coffee, or only within `scheduled_window_minutes` after the scheduled switch-on |
| `auto_off_busy_sensor` | _(empty)_ | Binary sensor that is on while the machine heats. The switch-off waits for a pause and notices a new coffee sooner |
| `auto_off_timer` | _(empty)_ | `timer` helper with "Restore" on: the countdown survives a restart, and you can see, extend or cancel it. One timer per machine |

**Don't cut the power too early.** Many machines go on heating when the power comes back, if it was cut while they were still on. At the next scheduled switch-on that can happen without water.

</details>

<details open>
<summary><strong>Section 9 -- Script first</strong></summary>

| Input | Default | Description |
|---|---|---|
| `first_scripts` | `[]` | Scripts to run first, one after another. Empty = off |
| `first_scripts_when` | `before_speech` | `before_speech`: when a coffee is done (after any wait for quiet hours), only if it will be spoken; the announcement waits for them. `switch_on`: when the schedule switches the machine on (not when you do it by hand); nothing waits. `both` |
| `first_scripts_pause` | `0` | Seconds after the scripts before speaking, so the speakers are ready |
| `first_scripts_max_wait` | `180` | The announcement waits at most this long for the scripts and the pause, then it is spoken anyway |

Each script gets the variables `speaker` (empty at the switch-on), `room`, `moment` (`before_speech` / `switch_on`) and `source` (`coffee_ready`). Scripts without fields ignore them. A power cycle that keeps the power off for 60 s delays the announcement by that much, plus the pause.

</details>

## Technical Notes

- **Mode:** `parallel` (max 10), so that a waiting announcement never holds up the scheduled switch-on
- The room, the voice and the line are chosen after the wait
- A newer coffee replaces one that is still waiting. Switching `enable_toggle` off while one waits cancels it
- The wait is part of the running automation: a restart of Home Assistant in that time loses the announcement (a push sent right away has arrived by then)
- Many machines only start when the power comes back. If the plug is on already at `schedule_time`, switching it on does nothing
- **Switch-off:** it has triggers of its own, disabled unless `auto_off_enabled` is on, so quiet hours, cooldown and the waiting announcement have no influence. A new coffee or the plug's own `off` ends the countdown; `unavailable` (a lost connection) doesn't. A countdown that has started is finished even when `enable_toggle` is switched off. Three tries, and the result goes to the logbook
- Without a timer helper, a restart loses the countdown. With one, only a countdown that ends exactly while Home Assistant is down is lost (Home Assistant doesn't fire `timer.finished` for it)
- The LLM call starts with the `[COFFEE READY]` marker, so it isn't taken for a spoken command
- **Script first:** the first script starts with `script.turn_on` right after the speaker is chosen, so it runs while the line is written; the others start one after another. Before speaking the automation waits until each script has run (its `last_triggered` is after the start, or it was already running) and is off again, then the pause, all within `first_scripts_max_wait`. The logbook says which scripts ran, how long it waited and whether it gave up

## Changelog

- **v1.4.0 (2026-12):** Script first (section 9)
- **v1.3.0 (2026-12):** Switch off afterwards (section 8)
- **v1.2.0 (2026-12):** Quiet hours can wait: `speak_later` with `quiet_push`, `quiet_max_wait`, `quiet_too_long`, `late_prompt`, `late_fixed_message`; token `{minutes}`
- **v1.1.0 (2026-12):** "Too old after"; a line held during a phone call counts as not spoken
- **v1.0.0 (2026-12):** Initial version

## Author

**madalone**

## License

See repository for license details.
