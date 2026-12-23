# Speaker Volume Sync

![header](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/alexa_ma_volume_sync_blueprint-header.jpeg)

Keeps the volume of paired speakers in sync -- bidirectionally. Change the volume on either device and its partner follows. Supports two sync modes: **Paired** (1:1 by list order) and **Group** (all devices sync together). Includes mute sync, duck guard integration with I-22 manual override support, and ESP boot protection for Voice PE satellites.

## How It Works

```
┌─────────────────────────────────────┐
│  List A volume/mute changes         │
│  List B volume/mute changes         │
└──────────────┬──────────────────────┘
               │
               ▼
┌─────────────────────────────────────┐
│  Gates:                             │
│  ├─ Not our own change coming back? │
│  ├─ Valid target(s) found?          │
│  ├─ Source device available?        │
│  ├─ Ducking gate (I-22 override)    │
│  ├─ Ducking grace period elapsed?   │
│  ├─ Sync direction allowed?        │
│  ├─ Boot/mute protection pass?     │
│  └─ Device playing? (optional)     │
└──────────────┬──────────────────────┘
               │
               ▼
┌─────────────────────────────────────┐
│  1. Turned up by hand while muted?  │
│     → end the mute                  │
│  2. Sync the mute where it differs  │
│  3. Muted → stop here               │
│  4. Follow this speaker:            │
│     ├─ Cooldown, re-read volume     │
│     ├─ Sync volume where it differs │
│     └─ Again until it's quiet (6 s) │
└─────────────────────────────────────┘
```

## Features

- Bidirectional volume sync between two lists of media players
- Paired mode (1:1 matching by list order) or Group mode (all devices sync together)
- Mute state synchronization. Volume 0 is never turned into a mute
- Turning a muted speaker up by hand ends the mute, also on the linked speakers (optional)
- Recognises its own changes, so it never pulls back the speaker you are turning
- Configurable sync direction (both ways, A to B only, B to A only)
- Volume tolerance threshold to prevent unnecessary updates
- Cooldown delay to absorb rapid volume changes
- Ducking flag integration -- pauses sync during TTS playback
- I-22 manual override -- notifies duck manager of user adjustments during ducking
- Ducking grace period after TTS finishes
- ESP boot protection -- ignores zero-volume reports from freshly booted devices
- Physical mute switch detection for Voice PE satellites
- Optional "only sync when playing" filter
- Duck guard snapshot updates after volume sync

## Prerequisites

- Home Assistant 2025.7.0+
- Media player entities (Alexa, Music Assistant, Sonos, ESP, etc.)
- An `input_boolean` entity for the ducking flag
- (Optional) ESPHome Voice PE satellites with physical mute switches

## Installation

1. Copy `speaker_volume_sync.yaml` to `config/blueprints/automation/madalone/`
2. Create automation: **Settings -> Automations -> Create -> Use Blueprint**

## Configuration

<details>
<summary><strong>Section 1 -- Device Pairing</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| List A -- media players | `[]` | First group of media players (e.g. Alexa Echo devices). Order must match List B in paired mode. |
| List B -- media players | `[]` | Second group of media players (e.g. Music Assistant speakers). Order must match List A in paired mode. |

</details>

<details>
<summary><strong>Section 2 -- Sync Settings</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| Sync mode | `paired` | Paired (1:1 matching) or Group (all devices sync together). |
| Ducking flag | _(empty)_ | `input_boolean` used by the Voice PE duck/restore system. |
| Ducking grace period | `3` s | Seconds to ignore volume changes after ducking ends. |
| Allow manual override during ducking | `true` | When enabled, manual volume changes during ducking notify the duck manager (I-22). |
| Sync direction | `both` | Both ways, A->B only, or B->A only. |
| Volume tolerance | `3` % | Minimum volume difference before sync fires. |
| Sync cooldown | `1` s | Minimum time between syncs; absorbs rapid changes. |
| Turning the volume up ends a mute | `true` | When a muted speaker is turned up by hand (dial, app, voice), the mute ends on it and on the linked ones. Automations and announcements never end a mute. |
| Only sync when playing | `false` | If enabled, sync only fires when at least one device is playing. |

</details>

<details>
<summary><strong>Section 3 -- ESP Boot Protection</strong></summary>

| Input | Default | Description |
|-------|---------|-------------|
| ESP physical mute switches | `[]` | Hardware mute switch entities for Voice PE satellites, same order as List B. |
| Boot protection window | `60` s | Seconds after a device comes back from unavailable to ignore zero-volume reports. |

</details>

## Technical Notes

- **Mode:** `restart`: the last change wins. The gates are conditions, so a run that would stop anyway never cancels one that is following a speaker
- **Own changes:** while a run follows a speaker, reports from the others whose context has a parent (caused by an automation) are ignored. HA keeps that context on an entity for 5 s after a service call, which is why the run keeps following for 6 s
- **Slow speakers:** an Echo reports a change 2-5 s late (sometimes later), so its state can't be used to decide that nothing needs sending. For 15 s after a run, a change by hand goes to all linked speakers, whatever they report; a mute is sent again only if it really changed
- **Late reports:** a speaker that only now reports what it was told, and agrees with all the others, starts nothing. HA stops marking such a report as caused by an automation after 5 s
- **Muted speakers don't pass their volume on.** An Echo can't really be muted: `alexa_media` sets its volume to 0 and puts the old one back, so setting its volume would make it audible
- If two linked speakers are turned by hand (on the devices themselves) within about 6 s, the second change isn't passed on
- After the cooldown delay, the source volume is re-read to capture the final level after rapid changes
- Boot protection and mute switch checks only apply to zero-volume events -- non-zero volume always syncs
- When ducking starts during the cooldown, the dialled volume goes to the duck manager's snapshot instead of the lowered speakers. If the speaker is turned further at that moment, the new volume goes there instead
- During ducking, only a change by hand is reported to the duck manager. A volume changed during ducking isn't passed on to the linked speakers
- Known limit: a speaker that reports more than 5 s late can still end up different after some quick changes in a row. The next change corrects it
- Works with any `media_player` entity -- Alexa, Sonos, ESP, Music Assistant, etc.

## Changelog

- **v1.2 (2026-12):** Two quick changes in a row (mute and unmute, mute and turn up, up and back) no longer leave an Echo muted or at the old volume: the sync took its late state for the current one and sent nothing. A late report of the sync's own change no longer counts as yours, so an Echo no longer stays at the lowered volume when speech starts right after you turned a dial. A volume dialled just as speech starts is no longer lost when you turn further. No changes to the inputs.
- **v1.1 (2026-12):** Turning a speaker down to 0 no longer mutes the others. That mute travelled back to the speaker itself and stayed when the volume went up again. Turning a muted speaker up by hand ends the mute. The sync no longer takes its own changes for yours. Volume changes during ducking are reported with `detected: true`, so the raised volume of a Voice PE is no longer kept as if you had chosen it.
- **v1.0:** Earlier state: bidirectional volume/mute sync, paired and group modes, ducking integration with I-22 manual override, ESP boot protection, and duck guard snapshot updates.

## Author

**madalone**

## License

See repository for license details.
