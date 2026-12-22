# UPS Power Cut (v1.1.0)

Shuts a device down cleanly during a power cut and starts it again when the power returns. It watches a UPS through its NUT status sensor. That UPS doesn't have to be the device's own, as long as both are on the same mains. A helper remembers how far the power cut has got, so after a Home Assistant restart the automation still knows whether it shut the device down, and a restart in the middle of a power cut still ends in a clean shutdown.

Good companions: a power-on script made from [Device Power On](../script/device_power_on-readme.md), a [Device Rescue](device_rescue-readme.md) for the same device to pause during the power cut, and an announcement script made from [Agent Announce](../script/agent_announce-readme.md) for spoken messages.

## How It Works

```
UPS status sensor (NUT)
   │
   ├─ OB ───────────────────────► 1 · On battery         helper none, or starting while
   │                                 helper → on_battery   step 3 runs (a new power cut)
   │                                 (starting: stop the power-on script, keep starting)
   │                                 pause automations, notify, speak
   │
   ├─ OB for "Shut down after" ─► 2 · Shut down          unless the helper is shut_down
   ├─ OB + LB (if "at once" on) ►    pause automations
   │                                 already off? → notify, done (helper → shut_down if it
   │                                   was starting, or "start it afterwards" is on)
   │                                 helper → shut_down, speak
   │                                 shutdown script, wait for the power to drop
   │                                 (up to "Shutdown tries" times)
   │                                 notify: shut down / did not shut down
   │
   ├─ OL for "Mains back for" ──► 3 · Mains back         only if the helper isn't none
   ├─ HA started, on mains           helper shut_down or starting?
   │                                   helper → starting
   │                                   let a shutdown in progress finish
   │                                   still off → power-on script
   │                                   wait until online → notify (+ speak if back)
   │                                 helper → none, paused automations on again
   │
   └─ HA started, on battery ───► 4 · Started on battery unless the helper is shut_down
                                     helper none? → step 1
                                     LB and "at once" on? → step 2 now
                                     else wait "Shut down after" (counted from the
                                     restart) unless OB goes away → step 2

Any other trigger: ignored, a step that is running carries on
```

## Key Design Decisions

### A helper remembers the stage

The input_select holds `none`, `on_battery`, `shut_down` or `starting`, and one decision (`v_step`) reads it with the trigger to pick the step. `shut_down` means "this automation will start the device when mains returns"; `starting` means it is doing that now. After a Home Assistant restart the automation still knows both. Use one helper per device, and only in this automation.

### The power reading decides "off"

A shutdown command can be missed (an infrared code that doesn't arrive, a device that doesn't answer). After each try the automation waits for the power to drop below **Off below**, and tries again up to **Shutdown tries** times. The notification says whether it worked, with the power reading.

### A device that was already off stays off

If the device already draws less than **Off below** when the shutdown is due, no shutdown is sent, and it isn't started when the power returns. Turn on **Start it afterwards even if it was already off** to have it started anyway. A device that is off because this automation was still starting it when the power failed again is always started when the power returns.

### Mains back takes over

When mains has been back for **Mains back for**, the mains-back step takes over, even from a shutdown that is still running. It first waits up to **Let a shutdown in progress finish** until the device is either off or running, and only then decides whether to run the power-on script.

### A power cut while it is being started

Power cuts often come in a row. If the UPS goes on battery again while step 3 is starting the device, that counts as a new power cut: the power-on script is stopped (so it can't switch the device on during the cut), the paused automations stay paused, and after **Shut down after** the device is shut down, or, if it hadn't started yet, started when mains returns. Flickers later in the same power cut don't send the power-cut notice again.

### A restart during a power cut

The UPS triggers only fire when the status changes, so after a Home Assistant restart while the UPS is already on battery they stay silent. Step 4 does their work: it waits **Shut down after**, counted from the restart (how long the power cut lasted before is unknown), unless the UPS leaves battery, and then shuts the device down; with low battery and **Shut down at once on low battery** on, at once.

### Paused automations

An automation like [Device Rescue](device_rescue-readme.md) would see the device go offline and try to bring it back in the middle of the shutdown. The automations you list are turned off when the UPS goes on battery (their running actions are stopped) and turned on again at the end.

## Features

- **Any UPS on the same mains:** reads the NUT status codes `OL`, `OB` and `LB`
- **Shutdown after a delay on battery**, or at once when the UPS reports low battery
- **Checked shutdown:** tries again until the power reading drops
- **A device that was already off stays off** (optional)
- **Starts it again** when mains has been back for a while, with your power-on script or by itself, and waits until it is online
- **Pauses automations** that would fight the shutdown
- **Notifications:** persistent, mobile or both, with your own titles and texts
- **Spoken messages** through an Agent Announce script: fixed text, or a line written by the LLM
- **Survives restarts:** the stage is kept in a helper, and a restart during a power cut still ends in a shutdown
- **Back-to-back power cuts:** a cut while the device is being started is handled as a new one

## Prerequisites

- Home Assistant 2024.10.0 or newer
- The [Network UPS Tools (NUT)](https://www.home-assistant.io/integrations/nut/) integration, with the UPS status sensor that shows the raw codes, e.g. `sensor.myups_status_data` (`OL`, `OB DISCHRG`, …)
- The device's power reading in W, e.g. from its smart plug
- A shutdown script that shuts the device down cleanly, e.g. by infrared or SSH
- A power-on script, if the device doesn't start by itself when the power returns. A script made from [Device Power On](../script/device_power_on-readme.md) works well
- One **input_select helper per device** with the options `none`, `on_battery`, `shut_down` and `starting`, with `none` first. Without `starting` the automation still works, but a power cut while the device is being started isn't handled, and the log says so once per power cut. A new helper starts at its first option. In YAML:

  ```yaml
  input_select:
    my_device_power_cut:
      name: My device power cut
      icon: mdi:power-plug-battery
      options:
        - none
        - on_battery
        - shut_down
        - starting
  ```

  Or in the UI: **Settings → Devices & services → Helpers → Create helper → Dropdown**, with the same four options in that order. Don't give the helper an `initial:` value: it would reset the stage at every restart.
- Optional: an announcement script made from [Agent Announce](../script/agent_announce-readme.md), for spoken messages
- Optional: a mobile notification service, e.g. `notify.mobile_app_phone` from the Companion app

## Installation

1. Copy `ups_power_cut.yaml` to `config/blueprints/automation/madalone/`. The Project Fronkensteen integration installs it for you.
2. Create the helper (see Prerequisites)
3. Create an automation: **Settings → Automations & scenes → Create automation → Create from blueprint → UPS Power Cut**. One automation per device

## Configuration

<details open>
<summary><strong>① UPS</strong></summary>

Which UPS tells about the power cut, and how long to wait.

| Input | Default | Description |
|---|---|---|
| UPS status sensor | _(required)_ | NUT status codes, e.g. `sensor.myups_status_data` (`OL`, `OB DISCHRG`, `OB LB`) |
| Shut down after | `3` min | 0 to 120. Time on battery before the device is shut down |
| Shut down at once on low battery | `true` | When the UPS reports low battery (`LB`), don't wait for the delay |
| Mains back for | `2` min | 0 to 60. How long mains must be back before the device is started again |

</details>

<details open>
<summary><strong>② Device</strong></summary>

| Input | Default | Description |
|---|---|---|
| Device name | `device` | Used in the notifications (`{name}`) |
| Power sensor | _(required)_ | The device's power reading in W, e.g. from its smart plug |
| Off below | `4` W | 0.5 to 500. Below this the device counts as switched off |
| Sensors that show it is online | `[]` | It counts as back online when ANY of these has a value (not `unavailable` or `unknown`), e.g. an uptime sensor. Empty = as soon as it draws power again |
| Progress helper | _(required)_ | The input_select with the options `none`, `on_battery`, `shut_down` and `starting` (first option `none`). Used only by this automation |

</details>

<details>
<summary><strong>③ Shutdown</strong></summary>

| Input | Default | Description |
|---|---|---|
| Shutdown script | _(required)_ | Shuts the device down cleanly, e.g. by infrared or SSH. Called without variables, and the automation waits for it to finish |
| Wait for it to switch off | `180` s | 10 to 900. After each try, how long to wait for the power to drop |
| Shutdown tries | `2` | 1 to 5 |
| Start it afterwards even if it was already off | `false` | Off = a device that is already off when the shutdown is due stays off |

</details>

<details>
<summary><strong>④ Power back</strong></summary>

| Input | Default | Description |
|---|---|---|
| Power-on script | _(empty)_ | Starts the device, e.g. made from the [Device Power On](../script/device_power_on-readme.md) blueprint. Runs only if the device is still off, with `automatic: true`. Empty = it starts by itself |
| Let a shutdown in progress finish | `5` min | 0 to 30. Waits at most this long for the device to be either off or already running |
| Wait for it to come online | `12` min | 1 to 60 |
| Automations to pause | `[]` | Turned off when the UPS goes on battery, and on again at the end, e.g. a [Device Rescue](device_rescue-readme.md) for this device |

</details>

<details>
<summary><strong>⑤ Announcements</strong></summary>

Spoken messages through an announcement script (made from the [Agent Announce](../script/agent_announce-readme.md) blueprint). With a prompt, the LLM writes the line and the text is the fallback. An empty text is not spoken.

| Input | Default | Description |
|---|---|---|
| Announcement script | _(empty)_ | Empty = no spoken messages |
| Power cut | _(empty)_ | Spoken when the UPS goes on battery |
| Power cut: prompt | _(empty)_ | Empty = no LLM |
| Shutting down | _(empty)_ | Spoken just before the shutdown script runs (not when the device was already off) |
| Shutting down: prompt | _(empty)_ | Empty = no LLM |
| Back online | _(empty)_ | Spoken when the device is online again after this automation shut it down |
| Back online: prompt | _(empty)_ | Empty = no LLM |

Every message is sent with `automatic: true`, so the announcement script's quiet hours apply. The `{name}`-style placeholders of ⑥ are not filled in here: write the device's name into the text.

</details>

<details>
<summary><strong>⑥ Notifications</strong></summary>

Written record. An empty text sends nothing. The placeholders each text can use are listed in the table.

| Input | Default | Description |
|---|---|---|
| Persistent notification | `false` | Shown in Home Assistant |
| Mobile notification service | _(empty)_ | E.g. `notify.mobile_app_phone`. Empty = none |
| Title during the power cut | `Power cut: {name}` | Placeholder: `{name}` |
| Title when the power is back | `Power back: {name}` | Placeholder: `{name}` |
| On battery | `Mains is off. The {name} will shut down in {minutes} minutes if it doesn't come back.` | Placeholders: `{name}`, `{minutes}` |
| Was already off | `Mains has been off for {minutes} minutes. The {name} was already off.` | Placeholders: `{name}`, `{minutes}` |
| Shut down | `Mains has been off for {minutes} minutes, so the {name} shut down cleanly. It will be started when power returns.` | Placeholders: `{name}`, `{minutes}`, `{power}` |
| Did not shut down | `Mains has been off for {minutes} minutes, but the {name} did not shut down (it draws {power} W). It will lose power when its UPS runs out.` | Placeholders: `{name}`, `{minutes}`, `{power}` |
| Back online | `Mains is back and the {name} is running again.` | Placeholders: `{name}`, `{timeout}`, `{power}` |
| Not back | `Mains is back, but the {name} is not online after {timeout} minutes. It may need its power button.` | Placeholders: `{name}`, `{timeout}`, `{power}` |

`{name}` is the device name, `{minutes}` the shutdown delay, `{power}` the power reading at that moment and `{timeout}` the online wait.

</details>

## Technical Notes

- **Mode:** `restart`. The top-level condition lets a trigger through only when a step acts on it (`v_step`, one decision that the steps read too). A trigger that matches no step (for example the UPS reporting low battery while the shutdown is already under way, or a short on-battery flicker) is stopped there, so it doesn't restart the automation and cancel the run in progress. Mains coming back still restarts a shutdown run, on purpose: the mains-back step takes over
- **Don't give the automation its own conditions:** keys you set on the automation replace the blueprint's keys of the same name. Even an empty `conditions: []` in the automation's YAML removes the conditions above, and with it the protection against cancelled shutdowns
- **Status codes** are read as words: `OB` anywhere means on battery, `LB` low battery, and mains means `OL` without `OB`
- **Home Assistant start** (`homeassistant: start`, which fires once Home Assistant has started, so pyscript is loaded): on mains it is a mains-back trigger, so a device that this automation shut down (or was starting) is still started again; on battery it starts step 4, also when the helper says `shut_down` but the device still draws power (a restart in the middle of the shutdown): then the shutdown runs again at once. A restart ends the run in progress; the helper keeps the stage
- **Low battery counts only on battery:** an `LB` code while on mains (e.g. while the battery recharges after a long cut) doesn't shut the device down
- **The power-on script is stopped** when a power cut begins and when a shutdown is due, so a script that is still cycling the plug can't switch the device on during the cut
- **Traces:** 20 are kept, because triggers that the condition blocks also store one
- **Unavailable power reading:** counts as neither off nor running, so it never ends a wait early
- **Short power cut:** when mains returns before the shutdown, no notification or message is sent; the helper goes back to `none` and the paused automations are turned on again. A persistent notification from the on-battery step stays until you dismiss it
- **Paused automations** are turned back on at the end, even one you had turned off yourself before the power cut
- **Persistent notification:** one per automation. Each step replaces the text of the step before, with the time in front
- **Script calls:** the shutdown script is called directly (the automation waits for it). The power-on script and the announcement script are started with `script.turn_on` (it doesn't wait), each with `automatic: true`
- **The device's own UPS:** the automation can't see its battery. If that battery would run out before **Shut down after**, shorten the delay

## Changelog

- **v1.1.0:** A power cut while the device is being started is handled as a new power cut (new helper option `starting`). A restart during a power cut still ends in a shutdown (new step 4), also when it came in the middle of the shutdown. Low battery counts only while on battery. A power-on script that is still running is stopped when a power cut begins or a shutdown is due. One decision (`v_step`) for the condition and the steps. 20 stored traces. "Was already off" default text no longer says it stays off
- **v1.0.1:** A trigger that doesn't apply at that moment (for example the UPS reporting low battery while the shutdown is already under way, or a short on-battery flicker) no longer cancels a shutdown in progress
- **v1.0.0:** Initial release

## Author

**madalone**

## License

See repository for license details.
