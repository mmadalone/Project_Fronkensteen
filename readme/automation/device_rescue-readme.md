# Device Rescue

Brings back a device that drops off the network, using remedies that don't need its network: an infrared code, a smart plug, a relay. It waits first, so a normal reboot or the device's own recovery isn't interrupted. Before it restarts anything, it checks that your network works and, optionally, asks another device whether the device is really gone, so a Home Assistant or network problem restarts nothing. Then it tries a mild remedy, and stronger ones in turn, each at most once per so many hours.

> **Works with:** [Device Power Cycle](../script/device_power_cycle_script-readme.md) as the last remedy · [Agent Announce](../script/agent_announce-readme.md) for the spoken messages · [UPS Power Cut](ups_power_cut-readme.md), which pauses this automation during a power cut and starts the device afterwards with [Device Power On](../script/device_power_on-readme.md)

## How It Works

```
All device sensors unavailable for "Early warning after"
        │
        ▼
  planned shutdown script ran recently? ── yes ──► do nothing
        │ no
        ▼
  early warning on? ──► "Is anyone affected" script (optional)
                    ──► speak the early warning
                        (not if a remedy ran in the last few minutes)
        │
        ▼
  wait until "Start the rescue after" ── back? ──► say it's back (if warned), end
        │ still gone
        ▼
  everything in "Must be available" has a value? ── no ──► notify, restart nothing
        │ yes
        ▼
  second opinion confirms? ── no / no answer ──► notify, restart nothing
        │ yes
        ▼
  first remedy ──► wait ── back? ──► notify + say it's back, end
        │ still gone
        ▼
  second remedy, then third remedy, each:
     ran too recently? ── yes ──► skip it (or end the rescue: failed)
     ask the second opinion again (optional) ── no ──► stopped
     run it ──► wait ── back? ──► recovered
        │
        ▼
  notify the outcome ──► say it's back, or say the rescue failed
```

## Key Design Decisions

### Remedies that don't need the device's network

A device that is off the network can't be told to restart over that network. The remedies are your own scripts, so they can use anything that reaches the device another way: an infrared code, a relay on its power button, or a smart plug.

### Two checks before anything is restarted

If Home Assistant itself has lost the network, every device looks unreachable. **Must be available** catches that: list a few entities that only have a value when your network works, and the infrared sender or plug that the remedy needs. The **second opinion** goes further: a script asks another device whether it can still reach the device. With one set, only a clear "yes, it's gone" starts a restart, unless you allow a rescue without an answer.

### Escalation with limits

Remedies get stronger in turn. The second and third run at most once per so many hours, and that count includes every run of the script, also by hand or from another automation, so a device that keeps dropping out isn't rebooted over and over. A remedy that ran too recently is skipped, or ends the rescue, as you choose.

### Quiet unless it matters

The early warning is off by default. When it's on, an optional script decides whether anyone is affected right now (for example, the film playing is a file on that device). There is no warning for a few minutes after one of the remedy scripts ran, so a restart you did yourself doesn't announce itself.

## Features

- Watches several sensors: unreachable only when **all** are unavailable, back as soon as **any** has a value
- Optional spoken early warning, only when someone is affected
- Network check and optional second opinion from another device before every restart
- Up to three remedies: a mild one, a stronger one, a last resort
- "At most once per N hours" for the stronger remedies, with skip or stop when one ran too recently
- Stays out of the way after a planned shutdown
- Spoken messages through an announcement script: fixed text, or a line written by the LLM with the text as fallback
- Persistent notification and phone notification with your own wording for each outcome

## Prerequisites

- Home Assistant 2025.7.0+
- Sensors that become `unavailable` when the device drops off, ideally two from different integrations. A ping binary sensor doesn't: it turns `off`. To use one, wrap it in a template sensor whose `availability` is the ping being on
- At least one remedy script that works without the device's network, e.g. an infrared command, a relay, or a [Device Power Cycle](../script/device_power_cycle_script-readme.md) script for a smart plug
- Optional: a second opinion script, an "is anyone affected" script (see [Scripts it calls](#scripts-it-calls))
- Optional: an announcement script made from [Agent Announce](../script/agent_announce-readme.md), and its requirements

## Installation

1. Copy `device_rescue.yaml` to `config/blueprints/automation/madalone/`. The Project Fronkensteen installer does this (core group)
2. Or import it from `https://github.com/mmadalone/Project_Fronkensteen/blob/main/automation/device_rescue.yaml`
3. Create automation: **Settings -> Automations -> Create -> Use Blueprint**

One automation per device.

## Configuration

<details open>
<summary><strong>① Device</strong></summary>

| Input | Default | Description |
|---|---|---|
| Device name (`device_name`) | `device` | Used in notifications as `{name}`, e.g. file server |
| Sensors that become unavailable with the device (`device_sensors`) | `[]` | Unreachable when ALL are unavailable, back when ANY has a value. Pick two from different integrations. Empty = it never runs |
| Start the rescue after (`rescue_delay`) | `180` s | 60 to 3600. Time unreachable before anything is restarted. Leave room for a normal reboot and for the device's own recovery |

</details>

<details>
<summary><strong>② Safety checks</strong></summary>

| Input | Default | Description |
|---|---|---|
| Second opinion script (`second_opinion_script`) | _(empty)_ | Asks another device. Empty = no second opinion |
| Ask the second opinion again before each stronger remedy (`recheck_opinion`) | `true` | Off = only the first answer counts, and the stronger remedies follow without asking again |
| Rescue even if the second opinion gives no answer (`rescue_without_answer`) | `false` | Off = nothing is restarted when the other device doesn't answer |
| Must be available (`must_be_available`) | `[]` | Entities that show your network works and the remedy can run, e.g. another computer and the infrared sender. One without a value = nothing is restarted |
| Planned shutdown scripts (`planned_scripts`) | `[]` | After one of these ran, there is no warning and no rescue for the time below |
| Stay out of the way after a planned shutdown (`planned_minutes`) | `20` min | 0 to 1440. 0 = the planned shutdown scripts have no effect |

</details>

<details open>
<summary><strong>③ Remedies</strong></summary>

| Input | Default | Description |
|---|---|---|
| First remedy (`first_script`) | _(empty)_ | Mild, e.g. restart the Wi-Fi. Empty = go straight to the second. No "at most once per" limit |
| Wait after the first remedy (`first_wait`) | `300` s | 30 to 3600 |
| Second remedy (`second_script`) | _(empty)_ | Stronger, e.g. reboot. Empty = never |
| Wait after the second remedy (`second_wait`) | `480` s | 30 to 3600 |
| Second remedy at most once per (`second_min_hours`) | `6` h | 0 to 168. Counts every run of that script, also by hand. 0 = no limit |
| When a remedy ran too recently (`when_blocked`) | `skip` | `skip`: skip it, try the next. `stop`: end the rescue there, reported as failed |
| Third remedy (last resort) (`third_script`) | _(empty)_ | E.g. power-cycle a smart plug. Runs if the second didn't help, or couldn't run. Empty = never |
| Wait after the third remedy (`third_wait`) | `300` s | 30 to 3600 |
| Third remedy at most once per (`third_min_hours`) | `6` h | 0 to 168. Counts every run of that script, also by hand. 0 = no limit |

</details>

<details>
<summary><strong>④ Announcements</strong></summary>

With a prompt, the LLM writes the line and the text is the fallback. With an empty prompt, the text is spoken as it is. Quiet hours are set in the announcement script. The spoken texts have no placeholders: write the device's name into them.

| Input | Default | Description |
|---|---|---|
| Announcement script (`announce_script`) | _(empty)_ | Made from Agent Announce. Empty = no spoken messages |
| Speak an early warning (`early_warning`) | `false` | Say that the device dropped out, before the rescue starts |
| Early warning after (`early_delay`) | `30` s | 5 to 600. Also the moment the automation starts watching, even with the early warning off. Must be shorter than "Start the rescue after" |
| Is anyone affected script (`affected_script`) | _(empty)_ | The early warning is spoken only if this says so. Empty = always |
| No early warning after a remedy ran (`manual_minutes`) | `5` min | 0 to 120. Keeps it quiet when you just restarted the device yourself with one of the remedy scripts. The rescue itself still runs |
| Early warning text (`early_text`) | `The device dropped out. I'm watching it.` | Spoken as it is without a prompt |
| Early warning prompt (`early_prompt`) | _(empty)_ | Empty = no LLM |
| Say when it is back (`announce_back`) | `true` | After a rescue, or after an early warning was spoken |
| Back online text (`back_text`) | `The device is back online.` | Spoken as it is without a prompt |
| Back online prompt (`back_prompt`) | _(empty)_ | Empty = no LLM |
| Say when the rescue failed (`announce_failed`) | `true` | After the last remedy didn't help |
| Rescue failed text (`failed_text`) | `I could not bring the device back. It probably needs its power button.` | Spoken as it is without a prompt |
| Rescue failed prompt (`failed_prompt`) | _(empty)_ | Empty = no LLM. Best left empty: this message has to be clear |

</details>

<details>
<summary><strong>⑤ Notifications</strong></summary>

A written record of what the rescue did. Every text can use `{name}` (the device name); each message also has its own placeholder, listed below.

| Input | Default | Description |
|---|---|---|
| Persistent notification (`persistent`) | `true` | Shown in Home Assistant |
| Mobile notification service (`notify_service`) | _(empty)_ | E.g. `notify.mobile_app_phone`. Empty = none |
| Title (`notify_title`) | `Device rescue: {name}` | Title of both notifications. Only `{name}` is filled in here |
| Brought back (`note_recovered`) | `it was unreachable. {remedy} brought it back.` | `{remedy}` = the name of the remedy script that helped |
| Not started: network or remedy unavailable (`note_network`) | `unreachable, but these are unavailable too: {entities}. Nothing was restarted.` | `{entities}` = what was unavailable |
| Not started: second opinion said no (`note_not_confirmed`) | `unreachable from Home Assistant, but nothing was restarted: {reason}.` | `{reason}` = the second opinion's `detail`, or a standard reason |
| Stopped: second opinion said no later (`note_stopped`) | `still unreachable, but nothing stronger was done: {reason}.` | Asked again before a stronger remedy. `{reason}` as above |
| Failed (`note_failed`) | `still unreachable after every remedy{reason}. It probably needs someone to look at it.` | `{reason}` = why a remedy was skipped, in brackets, or nothing |

</details>

## Scripts it calls

All of these are optional and are your own scripts. Scripts that must answer return their answer with a `stop` action and `response_variable`:

```yaml
- variables:
    result: {confirmed: true, detail: "the other device can't reach it either"}
- stop: "Checked"
  response_variable: result
```

| Script | Gets | Must return | When it fails or returns nothing |
|---|---|---|---|
| **Second opinion** | nothing | `confirmed` (true = really unreachable). Optional: `answered` (false = it couldn't tell; left out, it counts as answered when `confirmed` is there) and `detail` (a short reason, used as `{reason}`) | Counts as no answer: nothing is restarted, unless "Rescue even if the second opinion gives no answer" is on |
| **Is anyone affected** | nothing | `affected` (true = speak the early warning) | No early warning |
| **Remedies** | `automatic: true` | nothing | The next step follows as usual |
| **Announcement** | `message`, `prompt`, `automatic: true` | nothing | Nothing is spoken; the rescue goes on |

A second opinion script checks whether the device still answers from somewhere other than Home Assistant's own connection, e.g. by asking a media player whether it can open a folder on the device. An "is anyone affected" script looks at what the device is used for right now, e.g. whether something playing is a file stored on it.

## Technical Notes

- **Mode:** `single` / `max_exceeded: silent`. A new outage while a rescue runs is ignored
- The trigger fires when all sensors have been `unavailable` for "Early warning after". It fires on the change only: an outage that began before Home Assistant started isn't rescued, and a device that stays off isn't tried again until it has come back once
- "Back" means any sensor has a value, so neither `unavailable` nor `unknown`
- Times count from the moment the sensors went unavailable: the rescue starts after "Start the rescue after", which includes "Early warning after". If "Early warning after" is the longer one, the rescue starts right after the trigger
- The planned-shutdown check is made once, when the trigger fires
- Remedy scripts are called directly, so the rescue waits for each one to finish before its wait starts. A power cycle that keeps the plug off for 60 s adds those 60 s
- "At most once per" reads the script's `last_triggered`. The first remedy has no limit and uses the first second opinion
- Announcements start with `script.turn_on`, so a slow LLM never holds up the rescue
- Nothing is spoken when the rescue doesn't start or is stopped by the second opinion; those outcomes are only notified
- The persistent notification has one ID per automation, so each new message replaces the previous one. The time is put in front of it. The phone notification has no time
- Errors in the called scripts and the phone notification are caught (`continue_on_error`)

## Changelog

- **v1.2.0:** Notification title and wording, skip-or-stop when a remedy ran too recently, and whether to ask the second opinion again before each stronger remedy are now settings
- **v1.1.0:** Optional third remedy (last resort, e.g. power-cycle a smart plug). A remedy that ran too recently is skipped instead of ending the rescue
- **v1.0.1:** Also says that the rescue failed, and notifies, when the second remedy can't run because it already ran recently
- **v1.0.0:** Initial release

## Author

**madalone**

## License

See repository for license details.
