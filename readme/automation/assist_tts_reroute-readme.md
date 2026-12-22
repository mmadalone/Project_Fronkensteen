![Assist TTS Reroute](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/assist-tts-reroute-header.jpeg)

# Assist TTS Reroute

Speaks the answer to a question from a device with a weak or no speaker (e.g., Unfolded Circle Remote 3) on a room speaker, in the voice of the persona that answered. The device shows the same answer as text.

## How It Works

```
Voice button on the remote
        |
        v
HA Assist pipeline: STT --> agent "Fronkensteen Dispatcher"
        |                      |  asks pyscript.agent_dispatch who is on duty
        |                      |  passes the question to that ONE agent
        v                      v
answer as text on the      event project_fronkensteen_answer
device                         |
                               v
                           this automation --> tts_queue_speak --> room speaker
```

## Features

- **One question, one agent** -- the text on the device and the speech are the same answer, and an action runs once
- **Dispatcher integration** -- the persona on duty answers, in its own voice; keywords, time of day and budget fallback work as everywhere else
- **Simple commands without an agent (optional)** -- `input_boolean.ai_dispatcher_local_first` (off by default) lets Home Assistant handle "turn on the light" itself. Faster and free, but no persona text. The answer is spoken in the voice of the persona on duty
- **No dropped questions** -- `mode: queued`, no cooldown: questions in quick succession are all answered and spoken in order
- **Errors stay on the screen** -- an error text is shown on the device, not spoken
- **Voice directions stay off the screen** -- tags such as `[excited]` go to the voice only
- **Satellites are left alone** -- a question that carries a `device_id` (Voice PE, which speaks for itself) is not spoken here
- **Programmatic call filter** -- a question that starts with `[` (the `[MARKER]` convention) is not spoken
- **Kill switch** -- `input_boolean.ai_assist_tts_reroute_enabled` (shipped in `helpers_input_boolean.yaml`, off until you turn it on)

## The agent "Fronkensteen Dispatcher"

Part of the Project Fronkensteen integration (`custom_components/project_fronkensteen/conversation.py`), created with the voice feature group as `conversation.fronkensteen_dispatcher`. It isn't an LLM: it picks the agent and passes the question on.

| Situation | What happens |
|-----------|--------------|
| Dispatcher doesn't answer within 5 seconds, or names an agent that doesn't exist | Home Assistant's own agent answers |
| Dispatcher names this agent itself | Home Assistant's own agent answers, so it can't loop |
| The agent reports an error | The error is shown on the device and marked as an error in the event |

After every answer it fires `project_fronkensteen_answer` with `question`, `answer`, `error`, `handled_by` (`agent` or `home_assistant`), `agent`, `persona`, `tts_engine`, `tts_voice`, `device_id`, `satellite_id`, `conversation_id` and `language`.

## Cost Per Interaction

One agent call and one voice call. Speech recognition is billed by the assistant's STT engine. Remotes that end the run after the text (Unfolded Circle) don't make the assistant's own voice, so nothing is paid for audio nobody hears.

## Prerequisites

- Home Assistant 2025.7.0+
- Project Fronkensteen integration with the voice feature group
- `pyscript.tts_queue_speak` service (TTS queue)
- `pyscript.agent_dispatch` service (agent dispatcher)
- Presence sensors, only for the target mode `presence`

## Installation

1. Create an assistant for the device in **Settings -> Voice assistants** (e.g., "Rick - UC3")
2. Choose **Fronkensteen Dispatcher** as its conversation agent and switch **Prefer handling commands locally** off. What Home Assistant handles before the agent gets it is shown on the device, but not spoken; use `input_boolean.ai_dispatcher_local_first` instead
3. Choose that assistant on the device. A device without a choice of its own uses the preferred assistant, and then nothing is spoken here
4. Create the automation: **Settings -> Automations -> Create -> Use Blueprint**
5. Turn on `input_boolean.ai_assist_tts_reroute_enabled` (or pick your own input_boolean in the Kill switch input)

## Configuration

<details>
<summary><strong>① Speaker routing</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `target_mode` | `presence` | Speaker selection: presence (auto room), explicit, or broadcast. Presence needs a presence sensor in the room: a room without one is never picked, so choose explicit there |
| `explicit_speaker` | *(empty)* | Media player for explicit mode |
| `priority` | `2` | TTS queue priority (0=emergency, 4=ambient) |
| `message_max_age` | `5` | "Too old after": an announcement that had to wait longer, for example during a phone call, is dropped. `house` = `input_number.ai_tts_max_age_minutes` (alerts never), `0` = never, or a number of minutes |
| `announce` | `true` | Use announce mode on supported speakers. The queue then leaves lowering other players to the speaker itself, so a TV or Kodi in the same room keeps playing at full volume. Switch it off to have them lowered |
| `duck` | `true` | Lower other players during the speech. Has no effect on other players while announce mode is used |

</details>

<details>
<summary><strong>③ Safety</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| `kill_switch` | `input_boolean.ai_assist_tts_reroute_enabled` | Master toggle for rerouting. When OFF, pipeline TTS plays only on the source device. The default helper ships off: turn it on to start rerouting. |

</details>

## Technical Notes

- **Mode:** `queued`
- **Trigger:** event `project_fronkensteen_answer`, fired only by the agent Fronkensteen Dispatcher. Other conversations (dashboard, satellites, automations) don't start it
- **Not spoken:** answers that Home Assistant gives before the agent gets the question, for example from automations with a sentence trigger
- **Every question starts a new conversation** when the device sends no conversation ID (Unfolded Circle doesn't)

## Changelog

- **v2.0.0:** One question, one agent. Until now the device's own agent answered on the screen, and the same question was asked again with the dispatcher's agent: two different answers, and an action could be carried out twice. It also dropped questions within 5 seconds of any other conversation, and repeated text typed in Assist on the room speaker. The new agent Fronkensteen Dispatcher answers once, and this blueprint speaks that answer. **Breaking:** the device's assistant has to use the agent Fronkensteen Dispatcher, see Installation; without it nothing is spoken.
- **v1.4.0:** New input `message_max_age` ("Too old after"): what had to wait too long during a phone call is dropped.
- **v1.3.1:** Kill switch defaults to the shipped ai_ helper, `input_boolean.ai_assist_tts_reroute_enabled`, which starts off (each rerouted turn costs 2 LLM calls + 1 TTS call). **Breaking** if you made `input_boolean.assist_tts_reroute_enabled` yourself and left the input at its default: turn on the new helper, or pick the old one in the Kill switch input.
- **v1.3.0:** Satellite-exclusion guard -- replaces the broken `satellite_id` check with a `device_id` presence check. Voice PE satellites pass a device_id and are excluded; UC3 WebSocket pipelines pass none and are allowed; programmatic calls (also no device_id) are caught by the `[MARKER]` guard. Fixes Voice PE conversations being rerouted (double LLM + wrong agent).
- **v1.2.1:** Fix double-trigger bug -- programmatic `conversation.process` calls from other automations (Notification Follow-me, Email Follow-me, Charge Reminder, etc.) fire `eoc_finished` without a `satellite_id`, causing the reroute to re-process them (double LLM + double TTS + double speaker). Added `§3b` guard: skip events where user text starts with `[` (all blueprints use `[MARKER]` prefixes; real voice commands never do).
- **v1.2.0:** Re-process with dispatcher agent -- captures user question, calls dispatcher for agent + voice, re-asks with correct persona. Recursive loop protection via `mode: single` + cooldown.
- **v1.1.0:** Direct text capture with dispatcher voice (character/voice mismatch)
- **v1.0.0:** Initial implementation (`assist_pipeline/run/end` trigger -- did not fire for UC3)

## Author

**madalone**

## License

See repository for license details.
