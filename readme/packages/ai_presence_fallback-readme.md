# AI Presence Fallback — No-Presence Speaker

When room presence can't place you, spoken announcements go to a speaker you choose instead of being dropped. The package decides when presence counts as "down" (`binary_sensor.ai_presence_degraded`); the announcement paths (TTS queue, follow-me blueprints, system recovery alert, notification replay) read it and pick the speaker.

## What's Inside

- **Sensors:** 1 template binary sensor (`binary_sensor.ai_presence_degraded`)
- **Automations:** none
- **Input helpers:** 2 (defined in the consolidated helper files) -- 1 text, 1 number

## Entity Reference

| Entity ID | Type | Purpose |
|---|---|---|
| `binary_sensor.ai_presence_degraded` | template binary_sensor | On when N or more of the presence sensors listed in `entity_config.yaml` `fp2_zones` are unavailable or unknown. Listed sensors that don't exist at all (placeholders, typos, deleted entities) are not counted |
| `input_text.ai_no_presence_speaker` | input_text | House-wide no-presence speaker. Empty = feature off. `media_player.` may be omitted |
| `input_number.ai_presence_fallback_threshold` | input_number | N: how many presence sensors must be down (0-20, step 1). 0, or more than are configured = all of them |

### Attributes of `binary_sensor.ai_presence_degraded`

| Attribute | Meaning |
|---|---|
| `configured` | Number of presence sensors listed in `fp2_zones` |
| `unavailable_zones` | Zones whose sensor exists but is unavailable or unknown |
| `missing_zones` | Zones whose listed sensor doesn't exist (not counted; check for placeholders or typos in `fp2_zones`) |
| `threshold` | The effective N (after applying the 0 / too-large rule) |
| `someone_home` | False only when `sensor.occupancy_mode` is `away` |
| `available_speaker` | The house-wide speaker, normalised to `media_player.*` and available, whatever the home state. Blueprints use it together with their own `no_presence_mode` |
| `no_presence_speaker` | The same speaker, but empty when nobody is home (as well as when it is not set or not available). Used by `pyscript/tts_queue.py` |

The sensor is unavailable until `sensor.ai_zone_map` exists (boot). With no presence sensors configured it stays off.

## The rule

Every consumer follows the same rule: when the speaker may be used and one is set, use it if presence is down (the room scan is skipped) or if no presence sensor sees anyone. The speaker is the blueprint instance's own input first, else the house-wide `input_text.ai_no_presence_speaker`. With no speaker set, nothing changes, and that includes the threshold.

"May be used" depends on the consumer. The TTS queue's pyscript callers have no instance, so they use only the house-wide settings: the speaker is used only when someone is home. The four blueprints have a per-instance `no_presence_mode`: `home` = only when someone is home, `always` = also when nobody is home, `never` = never use the no-presence speaker for this instance (the blueprint's own fallback applies). "Down" is judged per instance by `presence_down_threshold`: `house` (default) follows `input_number.ai_presence_fallback_threshold`, `all` means all of the instance's own presence sensors, or type a number N of them. Invalid values fall back to `house`.

### Knobs

| Setting | House-wide | Per instance |
|---|---|---|
| Speaker | `input_text.ai_no_presence_speaker` | `no_presence_speaker` (replay: `fallback_satellite`) |
| When to use it | only when someone is home (fixed) | `no_presence_mode` |
| Sensors-down threshold | `input_number.ai_presence_fallback_threshold` | `presence_down_threshold` |

## Consumers

| Consumer | How it uses the fallback |
|---|---|
| `pyscript/tts_queue.py` | `target_mode: presence` skips the zone scan when presence is down and a house-wide speaker exists. Order: house-wide speaker, then `input_text.ai_default_speaker`, then the first known speaker |
| `notification_follow_me` (v3.22.0) | Inputs `no_presence_speaker`, `no_presence_mode`, `presence_down_threshold`; main flow, reminder loop and watchdog |
| `email_follow_me` (v1.6.0) | Inputs `no_presence_speaker`, `no_presence_mode`, `presence_down_threshold`; main flow and reminder loop |
| `system_recovery_alert` (v2.2.0) | Inputs `no_presence_speaker`, `no_presence_mode`, `presence_down_threshold`; with no speaker, or mode `never`, the alert is not spoken (persistent notification and mobile push still go out) |
| `notification_replay` (v2.2.0) | Its `fallback_satellite` is the per-instance speaker; the house-wide one is used if that is empty or unavailable. `no_presence_mode` defaults to `always` and `presence_down_threshold` to `all` (its own sensors) here, which keeps replay's earlier behaviour |
| `packages/ai_identity.yaml` | The WiFi-stale condition for the second household member is only judged while presence works, so dead presence sensors don't drop that person from `sensor.occupancy_mode` |

## Dependencies

- **Pyscript:** `pyscript/state_bridge.py` (publishes `sensor.ai_zone_map` from `entity_config.yaml` `fp2_zones`)
- **Package:** `ai_identity.yaml` (`sensor.occupancy_mode`)
- **Config:** `entity_config.yaml` `fp2_zones`

## Cross-References

- **Pyscript:** `pyscript/tts_queue.py` -- see `readme/pyscript/tts_queue-readme.md`
- **Blueprints:** `notification_follow_me`, `email_follow_me`, `system_recovery_alert`, `notification_replay` -- each has its own README
- **Dashboard:** the General speaker card has rows for both helpers and the binary sensor

## Notes

- No defaults are seeded. The Home Assistant fallbacks are the intended defaults: speaker empty (off), threshold 0 (all sensors).
- To remove a zone you won't reinstall, delete it from `entity_config.yaml` `fp2_zones` and restart Home Assistant so `sensor.ai_zone_map` is republished. Only listed sensors count towards the threshold.
- To refuse the house-wide speaker for one blueprint instance, set its `no_presence_mode` to `never`.
