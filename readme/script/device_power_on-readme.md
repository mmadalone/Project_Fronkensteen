# Device Power On (v1.0.1)

Starts a switched-off device that powers up by itself when its power returns (e.g. a computer set to "start after a power failure"), by cutting its smart plug and switching it back on. After a clean shutdown a computer draws almost nothing, so its power supply can keep standby power for a long time after the plug goes off. A short cut is then not seen as a power failure, and the computer stays off. So the plug stays off for a while (60 s by default), and a second, longer try follows if the device hasn't started.

It does nothing if the device is already running, or if the plug or its power reading is unavailable: it never cuts the power of a device it can't see. It tells you when the device didn't start, because then someone has to press its power button.

> **Works with:** [UPS Power Cut](../automation/ups_power_cut-readme.md), which calls it when mains is back after a power cut · [Agent Announce](agent_announce-readme.md) for the spoken messages · To restart a device that is running or frozen, use [Device Power Cycle](device_power_cycle_script-readme.md) instead · To bring back a device that drops off the network, see [Device Rescue](../automation/device_rescue-readme.md)

## How It Works

```
Called (e.g. by UPS Power Cut when mains is back)
        │
        ▼
  plug unavailable? ── yes ──► return started: false
        │ no
        ▼
  power reading unavailable? ── yes ──► return started: false
        │ no
        ▼
  power ≥ "Running from"? ── yes ──► return started: true (already running)
        │ no
        ▼
  speak "Before cutting the power" (if set)
        │
        ▼
  try 1: plug off for 60 s ──► plug on (again until it reports on)
         ──► wait up to 120 s for the power to rise
        │ still not running
        ▼
  try 2: plug off for 180 s ──► the same (no second try when set to 0,
         and none when the power reading has gone)
        │
        ▼
  running? ── yes ──► speak "It started" (if set) ──► return started: true
        │ no
        ▼
  power reading gone? ── yes ──► return started: false (no failure notice)
        │ no
        ▼
  notify, speak "It did not start" ──► return started: false
```

## Key Design Decisions

### A long cut, then a longer one

A computer's power supply can hold standby power for a long time after a clean shutdown. A cut shorter than that isn't a power failure to the computer, so "start after a power failure" doesn't start it. The first try keeps the plug off for 60 s. If the device still doesn't start, the second try keeps it off longer (180 s).

### The power reading decides, not the switch

A plug that is on says nothing about whether the computer runs. The script reads the plug's power sensor: at or above "Running from" the device counts as running. It checks before it starts and before each try, so a device whose power shows it running is never cut. Without a reading (`unavailable`, `unknown` or anything that isn't a number) it can't tell, so it doesn't cut at all: it returns "the power reading is unavailable", before the first try or instead of a later one.

### The plug goes back on

After each cut the plug is switched back on, also when the device didn't start, so the power button works when someone comes to press it. Switching on is retried until the plug reports `on`.

## Features

- Starts a device that only powers up when its power returns
- Leaves a device alone whose power shows it running
- Two tries with their own off times; the second is optional
- Retries the switch-on until the plug reports on
- Optional spoken messages before, after a start, and when it didn't start: fixed text, or a line written by the LLM with the text as fallback
- Persistent notification and phone notification when the device didn't start
- Returns `started` and `detail` to the caller

## Prerequisites

- Home Assistant 2024.10.0+
- A smart plug with a `switch` entity and a power sensor in W
- The device set to start when its power returns. On a computer this is a BIOS/UEFI setting, often called "Restore on AC power loss" or "After power failure"
- Optional: an announcement script made from [Agent Announce](agent_announce-readme.md), and its requirements

## Installation

1. Copy `device_power_on.yaml` to `config/blueprints/script/madalone/`. The Project Fronkensteen installer does this (core group)
2. Or import it from `https://github.com/mmadalone/Project_Fronkensteen/blob/main/script/device_power_on.yaml`
3. Create script: **Settings > Automations & Scenes > Scripts > Add > Use Blueprint**

One script per device.

## Configuration

<details open>
<summary><strong>① Device</strong></summary>

| Input | Default | Description |
|---|---|---|
| Smart plug (`target_switch`) | _(required)_ | The switch the device is plugged into |
| Power sensor (`power_sensor`) | _(required)_ | The plug's power reading in W. Shows whether the device is running |
| Running from (`on_power`) | `4` W | 0.5 to 500. At or above this the device counts as running |
| Device name (`device_name`) | `device` | Used in notifications as `{name}`, e.g. file server |

</details>

<details>
<summary><strong>② Tries</strong></summary>

How long the plug stays off, and how long to wait for the device to start afterwards.

| Input | Default | Description |
|---|---|---|
| First try: plug off for (`first_off`) | `60` s | 5 to 900 |
| Second try: plug off for (`second_off`) | `180` s | 0 to 1800. Only if the first try didn't start it. 0 = no second try |
| Wait for it to start (`start_wait`) | `120` s | 10 to 900. After each try, how long to wait for the power to rise |
| Switch-on attempts (`on_attempts`) | `5` | 1 to 20. Tries again until the plug reports on |
| Between switch-on attempts (`on_retry_delay`) | `15` s | 1 to 60 |

</details>

<details>
<summary><strong>③ Announcements</strong></summary>

Spoken through an announcement script made from Agent Announce. With a prompt, the LLM writes the line and the text is the fallback. An empty text is not spoken, even with a prompt. The texts have no placeholders: write the device's name into them.

| Input | Default | Description |
|---|---|---|
| Announcement script (`announce_script`) | _(empty)_ | Empty = no spoken messages |
| Before cutting the power (`start_text`) | _(empty)_ | Before the first try |
| Before cutting the power: prompt (`start_prompt`) | _(empty)_ | Empty = no LLM |
| It started (`started_text`) | _(empty)_ | After a try started it. Not spoken when it was already running |
| It started: prompt (`started_prompt`) | _(empty)_ | Empty = no LLM |
| It did not start (`failed_text`) | `The device did not start. It needs its power button.` | After the last try |
| It did not start: prompt (`failed_prompt`) | _(empty)_ | Empty = no LLM. Best left empty: this message has to be clear |

</details>

<details>
<summary><strong>④ Notifications</strong></summary>

Only when the device didn't start after its tries. The texts can use `{name}`.

| Input | Default | Description |
|---|---|---|
| Persistent notification (`persistent`) | `true` | Shown in Home Assistant |
| Mobile notification service (`notify_service`) | _(empty)_ | E.g. `notify.mobile_app_phone`. Empty = none |
| Title (`notify_title`) | `Power on failed: {name}` | Title of both notifications |
| Message (`note_failed`) | `The {name} did not start after its plug was switched off for {tries}. It needs its power button.` | `{tries}` = how long the plug was off, e.g. "60 and then 180 seconds" |

</details>

## Calling it

| Field | Default | Description |
|---|---|---|
| `automatic` | `false` | On: the announcement script respects its quiet hours. UPS Power Cut sets it |

Called directly with a `response_variable`, it returns:

| Key | Values |
|---|---|
| `started` | `true` when the device runs at the end (also when it already did), else `false` |
| `detail` | `it started`, `it was already running`, `it did not start`, `the plug is unavailable`, or `the power reading is unavailable` |

Started with `script.turn_on` (as UPS Power Cut does), the caller doesn't wait and gets no response.

## Technical Notes

- **Mode:** `single` / `max_exceeded: silent`. A second call while it runs is ignored
- "Running" means the power sensor reads at or above "Running from". A power sensor without a numeric value (`unavailable`, `unknown`, text) is never read as off: the script returns without cutting the plug
- When the plug or the power reading is unavailable it returns at once: no try, no notification, no spoken message. When the reading disappears between the tries, it skips the remaining tries and returns the same way
- If the plug is already off, the first try still keeps it off for the full time before switching it on
- Each switch-on attempt waits up to "Between switch-on attempts" for the plug to report `on`. After the last attempt the script goes on to wait for the power anyway
- The persistent notification has no fixed ID, so each failure adds its own. The time is put in front of it. The phone notification has no time
- Announcements start with `script.turn_on`, so a slow LLM never delays the tries
- Errors in the switch calls, the announcements and the phone notification are caught (`continue_on_error`)

## Changelog

- **v1.0.1:** Without a power reading (unavailable, unknown or not a number) it no longer cuts the plug; it returns "the power reading is unavailable". Before, a missing reading counted as 0 W, so the plug of a running device could be cut
- **v1.0.0:** Initial release

## Author

**madalone**

## License

See repository for license details.
