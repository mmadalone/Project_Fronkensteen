![Device Power Cycle (manual script)](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/device_power_cycle_script-header.jpeg)

# Device Power Cycle (v2.0.1)

Turns a switch or smart plug off, waits, and turns it back on. For speakers, routers, or a frozen computer on a smart plug. It switches the plug on again until it reports on, and tells you when it doesn't. With a power sensor it can leave a device alone that is already switched off, so a deliberate shutdown stays off. Without a power reading it doesn't cut the power at all.

> **Works with:** [Device Rescue](../automation/device_rescue-readme.md), as its last remedy · [Agent Announce](agent_announce-readme.md) for the spoken messages · To start a computer that is switched off, use [Device Power On](device_power_on-readme.md) instead · For power cycling on a schedule, use the [Device Power Cycle automation](../automation/device_power_cycle-readme.md)

## How It Works

```
Called (by you, an automation, or Device Rescue)
        │
        ▼
  switch unavailable? ── yes ──► return cycled: false
        │ no
        ▼
  power sensor set, but no reading? ──► wait up to 30 s for one
        │
        ▼
  already off?  (only if you set this up in ② Safety)
        ── yes ──► speak "Left alone" ──► return cycled: false
        │ no
        ▼
  still no reading? ── yes ──► notify ──► return cycled: false
        │ no
        ▼
  speak "Before cutting the power"
        │
        ▼
  switch off ──► wait (60 s) ──► switch on, wait 5 s
                                    ▲        │
                                    └── not on yet, up to 6 attempts
        │
        ▼
  on? ── yes ──► return cycled: true
        │ no
        ▼
  notify, speak "Did not come back on" ──► return cycled: false
```

Spoken messages need an announcement script. Without one, nothing is spoken.

## Features

- Power cycle for any switch entity, off for 5 to 300 seconds
- Optional power check: a device that draws almost nothing counts as switched off and is left alone. Without a reading the power isn't cut either
- Optional: leave the device alone when its switch is already off
- Retries the switch-on until the switch reports on
- Persistent notification and phone notification when it doesn't come back on, or when the power wasn't cut because there is no power reading
- Optional spoken messages: fixed text, or a line written by the LLM with the text as fallback
- Returns `cycled` and `detail` to the caller

## Prerequisites

- Home Assistant 2024.10.0+
- A switch entity that controls the device's power, and that stays reachable while the device is off. A Wi-Fi plug that gets its network from the router it cuts can't be switched back on from Home Assistant
- Optional: a power sensor in W, for the power check
- Optional: an announcement script made from [Agent Announce](agent_announce-readme.md), and its requirements

## Installation

1. Copy `device_power_cycle_script.yaml` to `config/blueprints/script/madalone/`. The Project Fronkensteen installer does this (core group)
2. Or import it from `https://github.com/mmadalone/Project_Fronkensteen/blob/main/script/device_power_cycle_script.yaml`
3. Create script: **Settings > Automations & Scenes > Scripts > Add > Use Blueprint**

One script per device.

## Configuration

<details open>
<summary><strong>① Device</strong></summary>

| Input | Default | Description |
|---|---|---|
| Target switch (`target_switch`) | _(required)_ | The switch entity to power cycle |
| Off duration (`delay_seconds`) | `60` s | 5 to 300. How long the device stays off |
| Device name (`device_name`) | `device` | Used in the notifications, e.g. file server |

</details>

<details>
<summary><strong>② Safety</strong></summary>

When to leave the device alone, and how hard to try to switch it back on.

| Input | Default | Description |
|---|---|---|
| Power sensor (`power_sensor`) | _(empty)_ | The plug's power reading in W. Without a reading the power isn't cut. Empty = no power check |
| Only if it draws at least (`min_power`) | `4` W | 0 to 500. Below this the device counts as switched off and is left alone. Only used with a power sensor |
| Leave it alone when the switch is off (`leave_off`) | `false` | Off = a switch that is off gets switched on at the end anyway, unless the power check leaves the device alone |
| Switch-on attempts (`on_attempts`) | `6` | 1 to 20. Tries again until the switch reports on |
| Between attempts (`on_retry_delay`) | `5` s | 1 to 60. Also the wait after the first attempt |

</details>

<details>
<summary><strong>③ Announcements</strong></summary>

Spoken through an announcement script made from Agent Announce. With a prompt, the LLM writes the line and the text is the fallback. An empty text is not spoken, even with a prompt. The texts have no placeholders: write the device's name into them.

| Input | Default | Description |
|---|---|---|
| Announcement script (`announce_script`) | _(empty)_ | Empty = no spoken messages |
| Before cutting the power (`start_text`) | `Cutting the power for a moment.` | Just before the switch goes off |
| Before cutting the power: prompt (`start_prompt`) | _(empty)_ | Empty = no LLM |
| Left alone (`skipped_text`) | `It is switched off, so I left its power alone.` | When the device is already off |
| Left alone: prompt (`skipped_prompt`) | _(empty)_ | Empty = no LLM |
| Did not come back on (`failed_text`) | `The power did not come back on. Someone has to switch it on.` | After the last attempt |
| Did not come back on: prompt (`failed_prompt`) | _(empty)_ | Empty = no LLM. Best left empty: this message has to be clear |

</details>

<details>
<summary><strong>④ Notifications</strong></summary>

Only when the switch doesn't come back on, or when the power wasn't cut because there is no power reading.

| Input | Default | Description |
|---|---|---|
| Persistent notification (`persistent`) | `true` | Shown in Home Assistant |
| Mobile notification service (`notify_service`) | _(empty)_ | E.g. `notify.mobile_app_phone`. Empty = none |

</details>

## Calling it

| Field | Default | Description |
|---|---|---|
| `automatic` | `false` | On: the announcement script respects its quiet hours. Device Rescue sets it |

Called directly with a `response_variable`, it returns:

| Key | Values |
|---|---|
| `cycled` | `true` when the switch was turned off and reports on again, else `false` |
| `detail` | `power cycled`, `the switch is unavailable`, `the switch is off`, `it draws only … W, so it is switched off`, `the power reading is unavailable`, or `the switch did not come back on` |

```yaml
- action: script.restart_router
  response_variable: result
- if: "{{ not result.cycled }}"
  then:
    - action: notify.persistent_notification
      data:
        message: "Router not restarted: {{ result.detail }}"
```

## Technical Notes

- **Mode:** `single` / `max_exceeded: silent`. A second call while it runs is ignored
- **`cycled: true` is about the switch, not the device.** It doesn't check whether the device itself started
- **Power sensor without a reading** (`unavailable`, `unknown`, or anything that isn't a number): the script waits up to 30 s for one. If none comes, the plug isn't touched, because the device may have been switched off on purpose. It tells you with the notifications of section ④ and speaks no message. If you want a power cycle without this check, leave the power sensor empty
- It doesn't wait when the switch is off and "Leave it alone when the switch is off" is on: then it returns at once
- When the switch is unavailable at the start, it returns at once: no attempt, no notification, no spoken message
- After each switch-on it waits "Between attempts" before it looks at the switch, so a run takes at least that much longer than the off duration. With the defaults it tries for up to 30 s
- Announcements start with `script.turn_on`: the power is cut without waiting for the message to end. Don't let the device you cut be the one that speaks
- Errors in the switch calls, the announcements and the phone notification are caught (`continue_on_error`)
- The persistent notification has no fixed ID, so each failure adds its own. The time is put in front of it. The phone notification has no time
- **A Home Assistant restart during the off time ends the script**, and the switch stays off. Scripts don't continue after a restart

## Changelog

- **v2.0.1:** With a power sensor that has no reading, it waits up to 30 s for one and then leaves the power alone, with a notification. Before, it cut the power without checking. Scripts without a power sensor don't change
- **v2.0.0:** Power check, leave-off option, switch-on retries, announcements, notification when it doesn't come back on, and a response. Existing scripts keep working without changes: the two old inputs are the same, and the new ones have defaults. What differs with the defaults: a run takes 5 s longer (it checks that the switch is on), a persistent notification appears when it doesn't come back on, an unavailable switch ends the script at once, and an error while switching off no longer stops it
- **v1.0:** Initial version: off, wait, on

## Author

**madalone**

## License

See repository for license details.
