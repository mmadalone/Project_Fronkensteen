# Agent Announce (v1.0.0)

A script blueprint that speaks a short message through the current agent. You give it a fixed message and, if you like, a prompt. With a prompt, the agent's LLM writes the line in character. When the LLM fails, takes too long or is switched off, the fixed message is spoken instead.

Automations call it with `script.turn_on`, so a slow LLM never holds them up. [Device Rescue](../automation/device_rescue-readme.md), [UPS Power Cut](../automation/ups_power_cut-readme.md) and [Device Power On](device_power_on-readme.md) speak through it: each has an **Announcement script** input for a script made from this blueprint.

## How It Works

```
script.turn_on (message, prompt, automatic)
        │
        ▼
quiet hours ───► automatic: true and inside quiet hours: stop, nothing is said
        │
        ▼
who speaks ────► the dispatcher's agent and voice, when it is used and answers
        │        otherwise the agent, TTS engine and voice set in ③
        ▼
the line ──────► prompt + LLM on + an agent: the LLM writes it (② time limit)
        │        otherwise, or when the LLM fails: the fixed message
        ▼
follow-me ─────► bypass on: claim, notification follow-me pauses
        │
        ▼
TTS queue speaks it (④: where, volume, chime, priority)
        │
        ▼
follow-me ─────► bypass on: wait until the queue reports it done (60 s at most), release
```

## Key Design Decisions

### The fixed message is always there

Every call carries a plain message, and the LLM can only replace it. A timeout, an error reply or an empty answer all fall back to the fixed message, so a message is never lost because of the LLM.

### Called with `script.turn_on`

`script.turn_on` starts the script and returns at once. Calling the script directly as an action makes the caller wait for the LLM and the speech.

### Quiet hours only for automatic calls

Callers mark a call `automatic: true` when nobody asked for it, for example an automation reporting something. Those calls stay silent during quiet hours. Any other call always speaks. Quiet hours are set once, here, and not in every automation that uses the script.

### The LLM request is marked

The text sent to the LLM starts with a `[NOTIFICATION — …]` marker that tells the agent to answer with speech only and to call no tools. Real voice commands never start with `[`, so `assist_tts_reroute` and reactive banter leave the call alone instead of answering it a second time.

## Features

- **Fixed text or an LLM line**, with the fixed text as the fallback
- **Agent and voice from the dispatcher**, or a fixed agent, TTS engine and voice
- **Quiet hours** for automatic calls, also across midnight
- **Where to speak:** where someone is, always on one speaker, or on all speakers, with a no-presence speaker for when no sensor sees anyone
- **Volume** for the message, put back afterwards
- **Announce mode, ducking, chime and priority**, passed to the TTS queue
- **Reactive banter** may comment on the message (off by default)
- **Notification follow-me pause** while the message is spoken (off by default)

## Prerequisites

- Home Assistant 2025.7.0 or newer
- [pyscript](https://github.com/custom-components/pyscript) with Project Fronkensteen's `pyscript/tts_queue.py` (`pyscript.tts_queue_speak`), which speaks every message
- For LLM lines: `pyscript/common_utilities.py` (`pyscript.conversation_with_timeout`) and a conversation agent, from the dispatcher or set in ③
- For the dispatcher (optional): `pyscript/agent_dispatcher.py` (`pyscript.agent_dispatch`). It is called only when **Use Dispatcher** is on **and** the entity in **Dispatcher enabled entity** (default `input_boolean.ai_dispatcher_enabled`) is on. If that entity doesn't exist, the dispatcher is skipped
- Without the dispatcher: a TTS engine. The default, `tts.home_assistant_cloud`, needs Home Assistant Cloud
- For the notification follow-me pause (optional, off by default): the scripts `script.refcount_bypass_claim` and `script.refcount_bypass_release`, made from the [Refcount Bypass -- Claim](refcount_bypass_claim-readme.md) and [Refcount Bypass -- Release](refcount_bypass_release-readme.md) blueprints ([INSTALL.md, Step 12](../../INSTALL.md#step-12-create-blueprint-instances)). Scripts with other IDs can be picked in ⑤

## Installation

1. Copy `agent_announce.yaml` to `config/blueprints/script/madalone/`. The Project Fronkensteen integration installs it for you.
2. Create a script: **Settings → Automations & scenes → Blueprints → Agent Announce → Create script**
3. Pick that script in the **Announcement script** input of the automations and scripts that should speak through it

## Configuration

<details open>
<summary><strong>① Quiet hours</strong></summary>

Calls made with `automatic: true` stay silent between these times. Other calls always speak.

| Input | Default | Description |
|---|---|---|
| Use quiet hours | `true` | Off = automatic calls speak at any time too |
| Quiet from | `23:30:00` | Start of quiet hours |
| Quiet until | `08:00:00` | End of quiet hours. The window can cross midnight |

</details>

<details>
<summary><strong>② Wording</strong></summary>

How the LLM writes lines for calls that include a prompt.

| Input | Default | Description |
|---|---|---|
| Let the LLM write lines | `true` | Off = always speak the fixed message |
| Style instructions | `Reply only with the words to say out loud: one short sentence, two at most. Stay in character. Do not ask questions and do not use any tools.` | Added after the prompt of every call |
| Longest wait for the LLM | `20` s | 5 to 120. After this, the fixed message is spoken |
| Let other agents react | `false` | On = reactive banter may comment on the message |

</details>

<details>
<summary><strong>③ Agent selection</strong></summary>

The dispatcher picks agent and voice. The other settings are used when it is off or gives no answer.

| Input | Default | Description |
|---|---|---|
| Use Dispatcher | `true` | Ask the agent dispatcher who is on duty |
| Dispatcher enabled entity | `input_boolean.ai_dispatcher_enabled` | The dispatcher is asked only while this is on |
| Conversation agent without the dispatcher | _(empty)_ | The agent that writes the line. Empty = speak the fixed message without the LLM |
| TTS engine without the dispatcher | `tts.home_assistant_cloud` | The TTS entity that speaks |
| TTS voice without the dispatcher | _(empty)_ | Empty = the engine's default voice |

</details>

<details>
<summary><strong>④ Speaker</strong></summary>

Where and how loud.

| Input | Default | Description |
|---|---|---|
| Where to speak | Where someone is | **Where someone is** (`presence`), **Always on the speaker below** (`explicit`) or **On all speakers** (`broadcast`) |
| Speaker | _(empty)_ | Only for "Always on the speaker below" |
| No-presence speaker | _(empty)_ | Only for "Where someone is": used when no presence sensor sees anyone, also when nobody is home. Empty = the house-wide setting (`input_text.ai_no_presence_speaker`) |
| Volume (0 = leave as it is) | `0` | 0 to 1, in steps of 0.05 |
| Restore the volume afterwards | `true` | Puts the speaker's volume back after the message |
| Use announce mode for TTS | `true` | Lowers the current audio, speaks, then resumes it |
| Bypass volume ducking | `false` | On = do not lower the volume of other speakers |
| Chime before the message | _(empty)_ | Audio file. Empty = no chime |
| Priority | 1 · Alert | 0 · Emergency, 1 · Alert, 2 · Normal, 3 · Low or 4 · Ambient. The TTS queue plays lower numbers first |

</details>

<details>
<summary><strong>⑤ Notification follow-me</strong></summary>

Pause notification follow-me while the message is spoken.

| Input | Default | Description |
|---|---|---|
| Bypass Notification Follow-Me | `false` | On = pause notification follow-me while the message is spoken |
| Refcount claim script | `script.refcount_bypass_claim` | Called before speaking, with `owner` set to this script's entity ID |
| Refcount release script | `script.refcount_bypass_release` | Called after the message, with the same `owner` |

</details>

### Script Fields (passed at call time)

| Field | Default | Description |
|---|---|---|
| `message` | _(required)_ | Fixed text. Spoken as it is, or as the fallback when a prompt is given |
| `prompt` | _(empty)_ | What the LLM should say. Empty = the fixed message is spoken |
| `automatic` | `false` | On: stay silent during quiet hours |

Example call from an automation:

```yaml
action: script.turn_on
target:
  entity_id: script.my_announcement
data:
  variables:
    message: "The washing machine is done."
    prompt: "Say that the washing machine has finished."
    automatic: true
```

## Technical Notes

- **Mode:** `queued`, max 5. A call that arrives while a message is being spoken waits its turn. With 5 runs already running or waiting, Home Assistant drops the next call and logs a warning
- **Quiet hours** compare the time of day, so a window across midnight works (23:30 to 08:00). Equal start and end times mean never quiet
- **Dispatcher:** its answer is used only when it names a TTS engine. Otherwise all of ③ is used: agent, TTS engine and voice together
- **LLM request:** the marker, your prompt, the style instructions, then "The plain version of the message is:" followed by the fixed message. A reply of type `error` counts as a failure
- **Cache:** LLM lines are not cached. Fixed messages use the TTS queue's `static` cache
- **Banter:** with **Let other agents react** on, the queue item carries the agent's persona (or `system`), the first 200 characters of the line and the topic `announcement`. Reactive banter only reacts when those are present
- **Follow-me release:** the script waits for the queue's `tts_queue_item_completed` event with this message's tag, for 60 s at most, then releases. The queue also sends that event for a message it doesn't play (for example while the queue is switched off), so the wait doesn't run the full 60 s then
- **Callers:** Device Rescue and UPS Power Cut always call it with `automatic: true`. Device Power On passes on its own `automatic` field

## Changelog

- **v1.0.0:** Initial release

## Author

**madalone**

## License

See repository for license details.
