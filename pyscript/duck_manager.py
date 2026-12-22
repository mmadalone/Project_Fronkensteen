"""Duck Manager — Unified Volume Ducking Engine.

Reference-counted session-based volume ducking for media players. The first
session captures current volumes and ducks; the last session ending restores.
Multiple sources (satellite wake, TTS queue, external callers) can overlap
safely. Crash recovery via JSON snapshot file; watchdog force-restores
stale sessions.
"""
import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from shared_utils import build_result_entity_name, load_entity_config

# =============================================================================
# Duck Manager — Unified Volume Ducking Engine
# =============================================================================
# Reference-counted session-based ducking. First session captures + ducks.
# Last session ending restores. Multiple sources can overlap safely.
#
# Sources:
#   satellite  — @state_trigger on assist_satellite entities
#   tts_queue  — via duck_manager_duck/restore service calls
#   external   — any caller via duck_manager_duck service
#
# Duck group + announcement players + satellites + vsync zones configured
# in entity_config.yaml. Crash recovery via JSON snapshot file.
# Watchdog force-restores stale sessions.
#
# Updated 2026-12-06 (v1.1.14): duck_manager_force_restore and
#   duck_manager_status are supports_response="optional", so the AI
#   dashboard buttons can call them (a button can't ask for a response).
#   duck_manager_status takes notify=true to post its report as a
#   persistent notification. Crash recovery now resumes media that ducking
#   paused (the startup handler declares _was_playing global).
# v1.1.16: crash recovery resumes paused media only when the snapshot is at
#   most SNAPSHOT_RESUME_MAX_AGE_S (10 min) old; volumes are always restored.
#   The snapshot records saved_at; older files fall back to their mtime.
# 2026-12-20: speakers come back at the volume they really had. The module
#   remembers what it sent to each speaker and what it put back, instead of
#   guessing from the value: a volume at or below the duck level used to count
#   as "already ducked" and came back at 50%, and the raised volume of the
#   announcement players counted as a change by the user and stayed (AP-102).
# =============================================================================

RESULT_ENTITY = "sensor.ai_duck_manager_status"
SNAPSHOT_FILE = Path("/config/pyscript/duck_snapshot.json")
# Crash recovery resumes media paused by a duck only from a snapshot younger
# than this. Older (HA was down a while): volumes are restored, media stays
# paused, so music doesn't start on its own hours later.
SNAPSHOT_RESUME_MAX_AGE_S = 600
SAME_VOLUME = 0.02             # speakers round: closer than this is the same volume
LATE_REPORT_S = 10.0           # an Echo reports a volume 3-5 s after it was set

# ── State ─────────────────────────────────────────────────────────────────────
_satellite_triggers = []       # holds factory-created trigger references (keep alive)
_sessions: dict = {}           # session_id → {source, detail, created_at}
_sessions_lock = asyncio.Lock()
_volume_snapshot: dict = {}    # entity_id → original_volume
_was_playing: dict = {}        # I-39: entity_id → True (media paused during duck)
_user_adjusted_during_duck: set = set()  # I-22: entities user adjusted while ducked
_lock = threading.Lock()
_sat_sessions: dict = {}       # satellite_entity → session_id
_last_duck_event: dict = {}    # {source, detail, duck_time, restore_time, duration_s, sessions}
_volume_aliases: dict = {}     # I-24: native_entity → ma_entity (same physical device)
_reverse_aliases: dict = {}    # I-24: ma_entity → native_entity
_sent: dict = {}               # entity_id → last volumes we sent, [(volume, time), ...]
_put_back: dict = {}           # entity_id → (volume it was put back to, time)
result_entity_name: dict = {}


def _ensure_result_entity_name(force: bool = False) -> None:
    global result_entity_name
    if force or not result_entity_name:
        result_entity_name = build_result_entity_name(RESULT_ENTITY)


def _set_result(state_value: str = "ok", **attrs: Any) -> None:
    _ensure_result_entity_name()
    attrs.update(result_entity_name)
    # Include last duck event attributes when idle
    if state_value == "idle" and _last_duck_event:
        attrs["last_duck_source"] = _last_duck_event.get("source", "")
        attrs["last_duck_detail"] = _last_duck_event.get("detail", "")
        attrs["last_duck_time"] = _last_duck_event.get("duck_time_iso", "")
        attrs["last_duck_duration_s"] = _last_duck_event.get("duration_s", 0)
        attrs["last_duck_sessions"] = _last_duck_event.get("sessions", 0)
    try:
        state.set(RESULT_ENTITY, value=state_value, new_attributes=attrs)  # noqa: F821
    except Exception as exc:
        log.warning(f"duck_manager: state.set failed: {exc}")  # noqa: F821


# ── Typed Helper Readers ──────────────────────────────────────────────────────

def _helper_float(entity_id: str, default: float) -> float:
    try:
        val = state.get(entity_id)  # noqa: F821
        if val and val not in ("unknown", "unavailable", ""):
            return float(val)
    except Exception:
        pass
    return default


def _helper_int(entity_id: str, default: int) -> int:
    try:
        val = state.get(entity_id)  # noqa: F821
        if val and val not in ("unknown", "unavailable", ""):
            return int(float(val))
    except Exception:
        pass
    return default


# ── Helper Getters ────────────────────────────────────────────────────────────

def _is_enabled() -> bool:
    try:
        return state.get("input_boolean.ai_duck_manager_enabled") != "off"  # noqa: F821
    except Exception:
        return True


def _get_duck_group() -> list:
    cfg = load_entity_config()
    speakers = cfg.get("duck", {}).get("group", [])
    if not speakers:
        log.error("duck_manager: duck group config is empty")  # noqa: F821
    return speakers


def _get_announcement_players() -> list:
    cfg = load_entity_config()
    speakers = cfg.get("duck", {}).get("announcement_players", [])
    if not speakers:
        log.error("duck_manager: announcement players config is empty")  # noqa: F821
    return speakers


def _get_duck_satellites() -> list:
    cfg = load_entity_config()
    satellites = cfg.get("duck", {}).get("satellites", [])
    if not satellites:
        log.error("duck_manager: duck satellites config is empty")  # noqa: F821
    return satellites


def _get_duck_volume() -> float:
    return _helper_float("input_number.ai_duck_volume", 0.1)


def _get_announcement_volume() -> float:
    return _helper_float("input_number.ai_duck_announce_volume", 0.5)


def _get_watchdog_timeout() -> float:
    return float(_helper_int("input_number.ai_duck_watchdog_timeout", 120))


def _get_restore_mode() -> str:
    try:
        val = state.get("input_select.ai_tts_restore_mode")  # noqa: F821
        if val in ("fixed", "dynamic"):
            return val
    except Exception:
        pass
    return "dynamic"


def _get_restore_fixed_delay() -> float:
    return _helper_float("input_number.ai_duck_restore_delay", 0.5)


def _get_restore_timeout() -> float:
    return _helper_float("input_number.ai_duck_restore_timeout", 25.0)


def _get_restore_post_buffer() -> float:
    """Post-playback buffer: HA entity goes idle before ESP finishes audio."""
    return _helper_float("input_number.ai_duck_post_buffer", 5.0)


def _get_duck_behavior() -> str:
    """I-39: Get duck behavior mode — volume, pause, or both."""
    try:
        val = state.get("input_select.ai_duck_behavior")  # noqa: F821
        if val in ("volume", "pause", "both"):
            return val
    except Exception:
        pass
    return "volume"


def _get_pre_delay_ms() -> int:
    """I-21: Get pre-delay in ms before first duck."""
    try:
        val = int(float(state.get("input_number.ai_duck_pre_delay_ms") or 0))  # noqa: F821
        if 0 <= val <= 2000:
            return val
    except Exception:
        pass
    return 0


def _get_allow_manual_override() -> bool:
    """I-22: Whether manual volume changes during duck are respected."""
    try:
        return state.get("input_boolean.ai_duck_allow_manual_override") != "off"  # noqa: F821
    except Exception as exc:
        log.warning("duck_manager: _ducking_active check failed: %s", exc)  # noqa: F821
        return True


# ── Volume Buddy Fallback ────────────────────────────────────────────────────


def _get_volume_buddies() -> dict:
    """Derive buddy map from vsync_zones in entity_config.yaml.

    For each vsync group, Alexa devices are unreliable reporters.
    Their buddy is the first non-Alexa member in the same group.
    """
    cfg = load_entity_config()
    vsync = cfg.get("vsync_zones", {})
    buddies = {}
    for group_name, zone_cfg in vsync.items():
        players = zone_cfg.get("players", [])
        alexa_list = zone_cfg.get("alexa", [])
        if not players:
            log.error(  # noqa: F821
                f"duck_manager: vsync zone {group_name} players config is empty"
            )
            continue
        alexa_set = set(alexa_list)
        # First non-Alexa player is the buddy for all Alexa devices in this group
        buddy = None
        for p in players:
            if p not in alexa_set:
                buddy = p
                break
        if buddy:
            for a in alexa_set:
                buddies[a] = buddy
    if buddies:
        log.info(f"duck_manager: volume buddies resolved: {buddies}")  # noqa: F821
    else:
        log.warning("duck_manager: no volume buddies resolved from vsync config")  # noqa: F821
    return buddies


def _get_default_volume() -> float:
    try:
        val = float(state.get("input_number.ai_duck_default_volume") or 0.5)  # noqa: F821
        if 0 <= val <= 1:
            return val
    except Exception:
        pass
    return 0.5


# ── I-24: Volume Alias Discovery ──────────────────────────────────────────────
# MA creates media_player entities that wrap native speakers (Sonos, ESPHome).
# When scripts set volume on the MA entity, the native entity's volume_level
# attribute lags 1-2s (UPnP propagation).  During capture, read from the MA
# entity instead — it always has the freshest value.

@pyscript_executor  # noqa: F821
def _build_volume_alias_map(duck_group_entities, announcement_entities):
    """Scan entity registry for MA media_player entities that wrap
    duck group / announcement members (same physical device).

    Two matching patterns:
      A) Shared unique_id, different platform (Sonos ↔ MA)
      B) MA unique_id == duck/announce entity_id (ESPHome HA Player Provider)

    Returns (forward_map, reverse_map).
    """
    import orjson as _orjson

    forward = {}
    reverse = {}
    try:
        with open("/config/.storage/core.entity_registry", "r") as f:
            data = _orjson.loads(f.read())
    except Exception:
        return forward, reverse

    entities = data.get("data", {}).get("entities", [])

    # All entities duck_manager manages
    managed_set = set(duck_group_entities) | set(announcement_entities)

    # Index managed entities: unique_id → (entity_id, platform)
    managed_uid_map = {}
    managed_eid_set = set()
    for ent in entities:
        eid = ent.get("entity_id", "")
        if eid in managed_set and eid.startswith("media_player."):
            uid = ent.get("unique_id", "")
            platform = ent.get("platform", "")
            if uid:
                managed_uid_map[uid] = (eid, platform)
            managed_eid_set.add(eid)

    # Find MA entities that alias managed entities
    for ent in entities:
        eid = ent.get("entity_id", "")
        if not eid.startswith("media_player.") or eid in managed_set:
            continue
        if ent.get("disabled_by"):
            continue
        if ent.get("platform", "") != "music_assistant":
            continue
        uid = ent.get("unique_id", "")
        if not uid:
            continue

        # Pattern A: shared unique_id (e.g. both have RINCON_...)
        if uid in managed_uid_map:
            native_eid, native_platform = managed_uid_map[uid]
            if native_platform != "music_assistant":
                forward[native_eid] = eid
                reverse[eid] = native_eid
                continue

        # Pattern B: MA unique_id IS the native entity_id
        # (ESPHome / SpotifyPlus HA Player Provider)
        if uid in managed_eid_set:
            forward[uid] = eid      # uid is the native entity_id
            reverse[eid] = uid

    return forward, reverse


async def _load_volume_aliases():
    """Build and cache volume alias maps. Called at startup and on reload."""
    global _volume_aliases, _reverse_aliases
    duck_group = _get_duck_group()
    announce = _get_announcement_players()
    fwd, rev = await _build_volume_alias_map(duck_group, announce)
    _volume_aliases = fwd
    _reverse_aliases = rev
    if fwd:
        log.info(f"duck_manager: volume aliases discovered: {fwd}")  # noqa: F821
    else:
        log.info("duck_manager: no volume aliases found (single-entity devices)")  # noqa: F821


# ── Volume Helpers ────────────────────────────────────────────────────────────

def _capture_volume(entity_id: str):
    """Read current volume_level. Returns float or None."""
    try:
        attrs = state.getattr(entity_id)  # noqa: F821
        if attrs and "volume_level" in attrs:
            return float(attrs["volume_level"])
    except Exception:
        pass
    return None


def _read_volume(entity_id: str):
    """Volume of a speaker and the entity it was read from: (volume, entity).

    I-24: the alias (Music Assistant entity of the same device) comes first,
    it has the freshest volume.
    """
    alias_id = _volume_aliases.get(entity_id)
    if alias_id:
        vol = _capture_volume(alias_id)
        if vol is not None:
            return vol, alias_id
    return _capture_volume(entity_id), entity_id


def _note_sent(entity_id: str, volume: float) -> None:
    """Remember a volume we gave a speaker (the last four are enough)."""
    _sent[entity_id] = (_sent.get(entity_id) or [])[-3:] + [(float(volume), time.time())]


def _is_ours(entity_id: str, volume: float, any_age: bool = False) -> bool:
    """Is this a volume we gave the speaker ourselves, and not somebody's change?

    The latest one counts, and earlier ones while a slow speaker can still
    report them.
    """
    sent = _sent.get(entity_id) or []
    for i, (vol, when) in enumerate(sent):
        if abs(vol - volume) > SAME_VOLUME:
            continue
        if any_age or i == len(sent) - 1 or time.time() - when < LATE_REPORT_S:
            return True
    return False


def _changed_since(entity_id: str, when: float) -> bool:
    """Has the entity reported anything new since then?"""
    try:
        return state.get(f"{entity_id}.last_updated").timestamp() > when  # noqa: F821
    except Exception:
        return True


def _original_volume(entity_id: str, volume: float, source: str) -> float:
    """The volume to go back to, given what the speaker reports now.

    Normally just that, however low. Only when the last ducking ended moments
    ago, or the speaker hasn't reported since, it can still show the volume we
    gave it for that ducking. Then it's the one we put back.
    """
    last = _put_back.get(entity_id)
    if (last is None or abs(volume - last[0]) <= SAME_VOLUME
            or not _is_ours(entity_id, volume, any_age=True)):
        return volume
    if time.time() - last[1] < LATE_REPORT_S or not _changed_since(source, last[1]):
        log.info(  # noqa: F821
            f"duck_manager: {entity_id} still shows {volume:.2f} from the last "
            f"ducking — using {last[0]:.2f}, which it was put back to"
        )
        return last[0]
    return volume


def _is_playing(entity_id: str) -> bool:
    try:
        return state.get(entity_id) == "playing"  # noqa: F821
    except Exception:
        return False


def _get_satellite_name(entity_id: str) -> str:
    """Derive a short name from satellite entity for logging."""
    try:
        attrs = state.getattr(entity_id)  # noqa: F821
        name = (attrs or {}).get("friendly_name", "")
        if name:
            name_lower = name.lower()
            for persona in ["rick", "quark", "deepee", "kramer"]:
                if persona in name_lower:
                    return persona
    except Exception:
        pass
    return entity_id.split(".")[-1][:20]


# ── Snapshot Persistence (file-based) ─────────────────────────────────────────

@pyscript_executor  # noqa: F821
def _save_snapshot_sync(snapshot: dict, path: str) -> bool:
    import json as _json
    try:
        with open(path, "w") as f:
            f.write(_json.dumps(snapshot))
        return True
    except Exception:
        return False


@pyscript_executor  # noqa: F821
def _load_snapshot_sync(path: str) -> dict:
    import json as _json
    import os as _os
    try:
        with open(path, "r") as f:
            data = _json.loads(f.read())
        if isinstance(data, dict) and "saved_at" not in data:
            # Snapshots written before v1.1.16 carry no timestamp: use the file's.
            data["saved_at"] = _os.path.getmtime(path)
        return data
    except Exception:
        return {}


@pyscript_executor  # noqa: F821
def _clear_snapshot_sync(path: str) -> None:
    import os
    try:
        os.remove(path)
    except Exception:
        pass


async def _save_snapshot():
    data = {
        "volumes": dict(_volume_snapshot),
        "was_playing": dict(_was_playing),
        "sent": {e: s[-1][0] for e, s in _sent.items() if s and e in _volume_snapshot},
        "saved_at": time.time(),
    }
    _save_snapshot_sync(data, str(SNAPSHOT_FILE))


async def _load_snapshot():
    return _load_snapshot_sync(str(SNAPSHOT_FILE))


async def _clear_snapshot():
    _clear_snapshot_sync(str(SNAPSHOT_FILE))


# ── Core Duck / Restore ───────────────────────────────────────────────────────

async def _capture_and_duck(skip_duck_entity: str = "") -> None:
    """Capture volumes and duck all players. Called on first session only.

    I-39: Also pauses playing media if duck_behavior is 'pause' or 'both'.
    skip_duck_entity: entity to exclude from ducking (e.g. TTS target speaker
    that supports native announce ducking — still captured for restore).
    """
    global _volume_snapshot, _last_duck_event, _was_playing

    duck_group = _get_duck_group()
    announce_players = _get_announcement_players()
    duck_vol = _get_duck_volume()
    announce_vol = _get_announcement_volume()
    behavior = _get_duck_behavior()

    if not duck_group and not announce_players:
        log.warning("duck_manager: no duck group or announcement players configured")  # noqa: F821
        return

    # Set ducking flag FIRST — blocks volume_sync before any volume changes
    try:
        state.set("sensor.ai_ducking_flag", "on",  # noqa: F821
                  new_attributes={"icon": "mdi:duck", "friendly_name": "AI Ducking Flag"})
    except Exception:
        pass

    # Clear I-22 user adjustment tracking for new duck session
    _user_adjusted_during_duck.clear()

    announce_set = set(announce_players)

    # Capture current volumes (first capture wins — don't overwrite)
    all_players = list(duck_group)
    for p in announce_players:
        if p not in all_players:
            all_players.append(p)

    # ── Pass 1: Primary capture (with I-24 alias resolution) ──
    # For entities with a volume alias (same physical device, different platform),
    # read from the alias entity first — it gets script-driven volume changes
    # instantly, while the duck group entity may lag 1-2s via UPnP.
    pass1_captures = {}
    for entity_id in all_players:
        if entity_id not in _volume_snapshot:
            vol, read_from = _read_volume(entity_id)
            if vol is not None:
                pass1_captures[entity_id] = _original_volume(entity_id, vol, read_from)
    with _lock:
        for entity_id, vol in pass1_captures.items():
            if entity_id not in _volume_snapshot:
                _volume_snapshot[entity_id] = vol

    # ── Pass 2: Buddy/default fallback for uncaptured devices ──
    buddies = _get_volume_buddies()
    default_vol = _get_default_volume()
    pass2_captures = {}
    pass2_log = []  # (level, msg) — log outside lock
    for entity_id in all_players:
        with _lock:
            already_captured = entity_id in _volume_snapshot
        if already_captured:
            continue
        # Try buddy's already-captured volume
        buddy_id = buddies.get(entity_id)
        if buddy_id:
            with _lock:
                buddy_vol_from_snapshot = _volume_snapshot.get(buddy_id)
            if buddy_vol_from_snapshot is not None:
                pass2_captures[entity_id] = buddy_vol_from_snapshot
                pass2_log.append(("info",
                    f"duck_manager: {entity_id} — using buddy volume "
                    f"{buddy_vol_from_snapshot:.2f} from {buddy_id}"
                ))
                continue
        # Try capturing buddy directly (buddy may not be in duck group)
        if buddy_id:
            buddy_vol = _capture_volume(buddy_id)
            if buddy_vol is not None:
                pass2_captures[entity_id] = buddy_vol
                pass2_log.append(("info",
                    f"duck_manager: {entity_id} — using buddy volume "
                    f"{buddy_vol:.2f} from {buddy_id}"
                ))
                continue
        # Last resort: default volume
        pass2_captures[entity_id] = default_vol
        pass2_log.append(("warning",
            f"duck_manager: {entity_id} — no volume captured, "
            f"no buddy available — using default {default_vol:.2f}"
        ))
    with _lock:
        _volume_snapshot.update(pass2_captures)
    for level, msg in pass2_log:
        if level == "info":
            log.info(msg)  # noqa: F821
        else:
            log.warning(msg)  # noqa: F821

    # Diagnostic: log full snapshot after capture
    with _lock:
        snap_copy = dict(_volume_snapshot)
    log.warning(  # noqa: F821
        f"duck_manager: capture complete — skip={skip_duck_entity or 'none'}, "
        f"snapshot={snap_copy}"
    )

    # ── I-39: Pause playing media if behavior is 'pause' or 'both' ──
    paused_count = 0
    if behavior in ("pause", "both"):
        for entity_id in duck_group:
            if entity_id in announce_set:
                continue
            if _is_playing(entity_id):
                try:
                    await service.call("media_player", "media_pause",  # noqa: F821
                                       entity_id=entity_id)
                    _was_playing[entity_id] = True
                    paused_count += 1
                except Exception as exc:
                    log.warning(f"duck_manager: pause {entity_id} failed: {exc}")  # noqa: F821

    # Duck: set all duck group players (except announcement) to duck volume
    # Guard: skip players whose volume capture failed (no snapshot = no restore)
    # I-39: skip volume duck if behavior is 'pause' only
    # Skip TTS target speaker — it handles ducking natively via announce mode
    ducked_count = 0
    if behavior in ("volume", "both"):
        for entity_id in duck_group:
            if entity_id in announce_set:
                continue
            if skip_duck_entity and entity_id == skip_duck_entity:
                log.info(  # noqa: F821
                    f"duck_manager: skipping duck for {entity_id} — "
                    f"TTS target with native announce"
                )
                continue
            if entity_id not in _volume_snapshot:
                log.warning(f"duck_manager: skipping duck for {entity_id} — no volume captured")  # noqa: F821
                continue
            if _volume_snapshot[entity_id] <= duck_vol:
                # Quieter than the duck level already: lowering would raise it
                _note_sent(entity_id, _volume_snapshot[entity_id])
                continue
            try:
                _note_sent(entity_id, duck_vol)
                await service.call("media_player", "volume_set",  # noqa: F821
                                   entity_id=entity_id, volume_level=duck_vol)
                ducked_count += 1
            except Exception as exc:
                log.warning(f"duck_manager: duck {entity_id} failed: {exc}")  # noqa: F821

    # Boost announcement players (same guard)
    boosted_count = 0
    for entity_id in announce_players:
        if entity_id not in _volume_snapshot:
            log.warning(f"duck_manager: skipping announce boost for {entity_id} — no volume captured")  # noqa: F821
            continue
        try:
            _note_sent(entity_id, announce_vol)
            await service.call("media_player", "volume_set",  # noqa: F821
                               entity_id=entity_id, volume_level=announce_vol)
            boosted_count += 1
        except Exception as exc:
            log.warning(f"duck_manager: announce boost {entity_id} failed: {exc}")  # noqa: F821

    # Record duck event start
    now = time.time()
    with _lock:
        first_session = next(iter(_sessions.values()), {})
        _last_duck_event = {
            "source": first_session.get("source", "unknown"),
            "detail": first_session.get("detail", ""),
            "duck_time": now,
            "duck_time_iso": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(timespec="seconds"),
            "restore_time": None,
            "restore_time_iso": "",
            "duration_s": 0,
            "sessions": 0,
        }

    log.info(  # noqa: F821
        f"duck_manager: ducked {ducked_count} players, "
        f"paused {paused_count}, boosted {boosted_count} announcement players, "
        f"snapshot={len(_volume_snapshot)} entries (behavior={behavior})"
    )


async def _wait_for_announcements_done() -> None:
    """Wait for announcement players to finish using configured restore mode."""
    mode = _get_restore_mode()
    announce_players = _get_announcement_players()

    if not announce_players:
        await asyncio.sleep(0.3)
        return

    if mode == "fixed":
        delay = _get_restore_fixed_delay()
        await asyncio.sleep(delay)
        return

    # Dynamic mode — pre-check: if nothing is playing right now, skip wait
    any_playing_now = False
    for p in announce_players:
        if _is_playing(p):
            any_playing_now = True
            break

    if not any_playing_now:
        # TTS already done (or never started). Brief buffer then return.
        await asyncio.sleep(0.3)
        # Post-buffer: ESP audio continues after HA entity goes idle
        post_buffer = _get_restore_post_buffer()
        if post_buffer > 0:
            await asyncio.sleep(post_buffer)
        return

    # Something IS playing — wait for it to finish (Phase 2 only)
    timeout = _get_restore_timeout()
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        any_playing = False
        for p in announce_players:
            if _is_playing(p):
                any_playing = True
                break
        if not any_playing:
            break
        await asyncio.sleep(0.25)  # I-21: tighter polling for faster restore

    # Post-buffer: ESP hardware continues playing decoded audio after HA
    # entity state flips to idle (HTTP stream done ≠ speaker done)
    post_buffer = _get_restore_post_buffer()
    if post_buffer > 0:
        await asyncio.sleep(post_buffer)


async def _restore_and_verify() -> None:
    """Restore all captured volumes, then verify and retry if needed.

    I-39: Also resumes media that was paused during duck.
    I-22: Skips restore for entities the user manually adjusted.
    """
    global _volume_snapshot, _last_duck_event, _was_playing

    # Take snapshot copy and clear immediately (prevent double-restore)
    saved_snapshot = dict(_volume_snapshot)
    _volume_snapshot = {}
    paused_players = dict(_was_playing)
    _was_playing = {}
    user_adjusted = set(_user_adjusted_during_duck)
    _user_adjusted_during_duck.clear()

    log.warning(  # noqa: F821
        f"duck_manager: restore starting — "
        f"snapshot={saved_snapshot}, "
        f"paused={list(paused_players.keys())}, "
        f"user_adjusted={list(user_adjusted)}"
    )

    if not saved_snapshot and not paused_players:
        log.warning("duck_manager: nothing to restore (empty snapshot)")  # noqa: F821
        try:
            state.set("sensor.ai_ducking_flag", "off",  # noqa: F821
                      new_attributes={"icon": "mdi:duck", "friendly_name": "AI Ducking Flag"})
        except Exception:
            pass
        return

    # Pass 1: restore all volumes (skip user-adjusted entities)
    # I-24: Before restoring, check if the volume was changed during the duck
    # session.  Read from alias (MA entity) first, then fall back to the
    # entity itself.  If current volume differs from the snapshot AND isn't one
    # we set ourselves, something intentionally changed it — keep that instead.
    skipped_user = []
    targets = {}  # entity_id → volume it really gets
    for entity_id, vol in saved_snapshot.items():
        if entity_id in user_adjusted:
            skipped_user.append(entity_id)
            _put_back.pop(entity_id, None)
            continue
        restore_vol = vol
        current_vol, source = _read_volume(entity_id)
        if (current_vol is not None
                and not _is_ours(entity_id, current_vol)
                and abs(current_vol - vol) > SAME_VOLUME):
            log.info(  # noqa: F821
                f"duck_manager: {entity_id} — volume changed during duck "
                f"({vol:.2f} → {current_vol:.2f} via {source}), "
                f"restoring to current value"
            )
            restore_vol = current_vol
        targets[entity_id] = restore_vol
        sent = _sent.get(entity_id) or [(None, 0)]
        left_alone = (sent[-1][0] is not None and abs(sent[-1][0] - restore_vol) < 0.005
                      and current_vol is not None and abs(current_vol - restore_vol) < 0.005)
        _put_back[entity_id] = (restore_vol, time.time())
        if left_alone:
            continue
        try:
            _note_sent(entity_id, restore_vol)
            await service.call("media_player", "volume_set",  # noqa: F821
                               entity_id=entity_id, volume_level=restore_vol)
        except Exception as exc:
            log.warning(f"duck_manager: restore {entity_id} failed: {exc}")  # noqa: F821

    # I-39: Resume paused media players
    resumed_count = 0
    for entity_id in paused_players:
        try:
            await service.call("media_player", "media_play",  # noqa: F821
                               entity_id=entity_id)
            resumed_count += 1
        except Exception as exc:
            log.warning(f"duck_manager: resume {entity_id} failed: {exc}")  # noqa: F821

    # Wait for players to process
    await asyncio.sleep(1.5)

    # Pass 2: verify and retry. Against the volume it really got: a change
    # kept above was undone here. Not when somebody turned it meanwhile.
    retried = []
    for entity_id, target_vol in targets.items():
        if entity_id in _user_adjusted_during_duck:
            _put_back.pop(entity_id, None)
            continue
        current = _capture_volume(entity_id)
        if current is None:
            log.warning(f"duck_manager: {entity_id} volume unreadable, skipping retry")  # noqa: F821
            continue
        if abs(current - target_vol) > 0.05:
            try:
                _note_sent(entity_id, target_vol)
                await service.call("media_player", "volume_set",  # noqa: F821
                                   entity_id=entity_id, volume_level=target_vol)
                retried.append(entity_id)
            except Exception as exc:
                log.warning(f"duck_manager: retry restore {entity_id} failed: {exc}")  # noqa: F821

    # Clear ducking flag
    try:
        state.set("sensor.ai_ducking_flag", "off",  # noqa: F821
                  new_attributes={"icon": "mdi:duck", "friendly_name": "AI Ducking Flag"})
    except Exception:
        pass

    # Update last duck event with restore info
    now = time.time()
    with _lock:
        session_count = len(_sessions)
        if _last_duck_event:
            _last_duck_event["restore_time"] = now
            _last_duck_event["restore_time_iso"] = datetime.fromtimestamp(now, tz=timezone.utc).isoformat(timespec="seconds")
            duck_t = _last_duck_event.get("duck_time", now)
            _last_duck_event["duration_s"] = round(now - duck_t)
            _last_duck_event["sessions"] = session_count + 1

    log.info(  # noqa: F821
        f"duck_manager: restored {len(saved_snapshot)} volumes "
        f"(retried={retried}, skipped_user={skipped_user}, "
        f"resumed={resumed_count})"
    )


# ── Session Management ────────────────────────────────────────────────────────

async def _add_session(source: str, detail: str = "") -> str:
    """Add a ducking session. Capture+duck if first. Returns session_id.

    I-21: On first session, apply pre-delay before capture+duck.
    """
    ts = int(time.time() * 1000)
    session_id = f"{source}_{detail}_{ts}" if detail else f"{source}_{ts}"

    async with _sessions_lock:
        is_first = len(_sessions) == 0
        _sessions[session_id] = {
            "source": source,
            "detail": detail,
            "created_at": time.time(),
        }

    if is_first:
        # I-21: Pre-delay before first duck
        pre_delay_ms = _get_pre_delay_ms()
        if pre_delay_ms > 0:
            await asyncio.sleep(pre_delay_ms / 1000)
        # Skip ducking the TTS target speaker — it uses native announce ducking
        skip = detail if source == "tts_queue" else ""
        await _capture_and_duck(skip_duck_entity=skip)

    await _update_status()
    return session_id


async def _remove_session(session_id: str) -> bool:
    """Remove a session. Returns True if this was the last session."""
    async with _sessions_lock:
        _sessions.pop(session_id, None)
        return len(_sessions) == 0


async def _clear_all_sessions() -> None:
    global _sessions
    async with _sessions_lock:
        _sessions = {}


async def _update_status() -> None:
    async with _sessions_lock:
        count = len(_sessions)
        sources = list(set([s["source"] for s in _sessions.values()]))
    _set_result(
        "ducking" if count > 0 else "idle",
        op="status",
        active_sessions=count,
        sources=sources,
        snapshot_entries=len(_volume_snapshot),
    )


# ── Satellite Trigger (dynamic via state_trigger_factory) ─────────────────────
# Triggers are registered at startup from entity_config.yaml duck.satellites.
# To add/remove satellites: update entity_config.yaml → pyscript.reload or HA restart.
# Pattern: https://hacs-pyscript.readthedocs.io/en/stable/reference (factory)

def _satellite_trigger_factory(entity_id):
    """Create a @state_trigger for a single satellite entity."""
    @state_trigger(entity_id)  # noqa: F821
    async def _sat_trigger(var_name=None, value=None, old_value=None):
        await _on_satellite_change(var_name=var_name, value=value, old_value=old_value)
    return _sat_trigger


async def _on_satellite_change(var_name=None, value=None, old_value=None):
    """Handle satellite state changes for duck/restore.

    Called by dynamically registered triggers (see _duck_manager_startup).
    The input_text.ai_duck_satellites helper controls which satellites are
    ACTIVE for ducking (removing one disables it without a code edit).
    """
    if not _is_enabled():
        return

    # Check configured satellites (allows disabling via entity_config without code edit)
    configured = _get_duck_satellites()
    if var_name not in configured:
        return

    new_val = value or ""
    old_val = old_value or ""

    # If satellite goes unavailable/unknown while we have a session, clean it up
    if new_val in ("unavailable", "unknown"):
        sid = _sat_sessions.pop(var_name, None)
        if sid:
            log.warning(  # noqa: F821
                f"duck_manager: satellite {_get_satellite_name(var_name)} went "
                f"{new_val} during duck — cleaning up session {sid}"
            )
            is_last = await _remove_session(sid)
            if is_last:
                await _restore_and_verify()
                await _clear_snapshot()
            await _update_status()
        return

    # Ignore transitions FROM unavailable/unknown (boot-up)
    if old_val in ("unavailable", "unknown"):
        return

    sat_name = _get_satellite_name(var_name)

    if old_val == "idle" and new_val != "idle":
        # Satellite woke up → duck (but only one session per satellite)
        async with _sessions_lock:
            already_active = var_name in _sat_sessions and _sat_sessions[var_name] in _sessions
        if already_active:
            log.info(  # noqa: F821
                f"duck_manager: satellite {sat_name} re-activated — "
                f"session {_sat_sessions[var_name]} still active, skipping"
            )
            return
        session_id = await _add_session("satellite", sat_name)
        _sat_sessions[var_name] = session_id
        await _save_snapshot()
        log.info(  # noqa: F821
            f"duck_manager: satellite {sat_name} active → duck "
            f"(session={session_id})"
        )

    elif new_val == "idle" and old_val != "idle":
        # Satellite went idle → maybe restore
        # I-23: Configurable idle delay — LLM-based agents need longer than
        # the 2s default because the pipeline may time out before the LLM
        # responds, causing the satellite to go idle while the agent's tool
        # call (and its mark_user_adjusted) is still pending.
        idle_delay = _helper_float("input_number.ai_duck_idle_delay", 2.0)
        log.warning(f"duck_manager: satellite idle — waiting {idle_delay}s before restore check")  # noqa: F821
        await asyncio.sleep(idle_delay)

        # Check this satellite is still idle
        try:
            current = state.get(var_name)  # noqa: F821
            if current != "idle":
                return
        except Exception:
            return

        # Check ALL configured satellites are idle
        all_idle = True
        for sat_entity in configured:
            try:
                s = state.get(sat_entity)  # noqa: F821
                if s and s not in ("idle", "unavailable", "unknown"):
                    all_idle = False
                    break
            except Exception:
                pass

        if not all_idle:
            sid = _sat_sessions.pop(var_name, None)
            if sid:
                is_last = await _remove_session(sid)
                if is_last:
                    await _restore_and_verify()
                    await _clear_snapshot()
                await _update_status()
            return

        # All satellites idle — wait for announcements to finish
        await _wait_for_announcements_done()

        # Remove all satellite sessions
        for sat_e in list(_sat_sessions):
            sid = _sat_sessions.pop(sat_e, None)
            if sid:
                await _remove_session(sid)

        # If no sessions remain, restore
        async with _sessions_lock:
            remaining = len(_sessions)
        if remaining == 0:
            await _restore_and_verify()
            await _clear_snapshot()

        await _update_status()
        log.info(  # noqa: F821
            f"duck_manager: all satellites idle → restored "
            f"(remaining={remaining})"
        )


# ── Test Mode ────────────────────────────────────────────────────────────────

def _is_test_mode() -> bool:
    try:
        return str(
            state.get("input_boolean.ai_test_mode") or "off"  # noqa: F821
        ).lower() == "on"
    except NameError:
        return False


# ── Services ──────────────────────────────────────────────────────────────────

@service(supports_response="only")  # noqa: F821
async def duck_manager_duck(source: str = "external", detail: str = ""):
    """
    yaml
    name: Duck Manager Duck
    description: Start a ducking session. Captures and ducks on first session.
    fields:
      source:
        name: Source
        description: "Who initiated: satellite, tts_queue, external"
        default: external
        selector:
          text:
      detail:
        name: Detail
        description: Extra context (e.g. speaker name)
        required: false
        selector:
          text:
    """
    # Returns: {status, op, session_id}
    if _is_test_mode():
        log.info("duck_manager [TEST]: would start ducking session source=%s detail=%s", source, detail)  # noqa: F821
        return {"status": "test_mode_skip", "op": "duck", "session_id": "test_noop"}

    if not _is_enabled():
        return {"status": "disabled", "op": "duck_manager_duck",
                "session_id": ""}

    session_id = await _add_session(source, detail)
    await _save_snapshot()
    return {
        "status": "ok",
        "op": "duck_manager_duck",
        "session_id": session_id,
    }


@service(supports_response="only")  # noqa: F821
async def duck_manager_restore(session_id: str = "",
                               wait_for_playback: bool = True):
    """
    yaml
    name: Duck Manager Restore
    description: End a ducking session. Restores volumes when last session ends.
    fields:
      session_id:
        name: Session ID
        description: Session ID returned by duck_manager_duck
        required: true
        selector:
          text:
      wait_for_playback:
        name: Wait for Playback
        description: Wait for announcement players to finish before restoring
        default: true
        selector:
          boolean:
    """
    # Returns: {status, op, restored?, remaining_sessions?, error?}
    if _is_test_mode():
        log.info("duck_manager [TEST]: would restore ducking session=%s", session_id)  # noqa: F821
        return {"status": "test_mode_skip"}

    if not session_id:
        return {"status": "error", "op": "duck_manager_restore",
                "error": "session_id required"}

    is_last = await _remove_session(session_id)

    if is_last:
        if wait_for_playback:
            await _wait_for_announcements_done()
        await _restore_and_verify()
        await _clear_snapshot()

    await _update_status()
    return {
        "status": "ok",
        "op": "duck_manager_restore",
        "restored": is_last,
        "remaining_sessions": len(_sessions),
    }


@service(supports_response="optional")  # noqa: F821
async def duck_manager_force_restore():
    """
    yaml
    name: Duck Manager Force Restore
    description: Emergency — clear all sessions and restore volumes immediately.
    """
    if _is_test_mode():
        log.info("duck_manager [TEST]: would force-restore all sessions")  # noqa: F821
        return {"status": "test_mode_skip"}

    await _clear_all_sessions()
    _sat_sessions.clear()
    await _restore_and_verify()
    await _clear_snapshot()
    await _update_status()
    log.warning("duck_manager: FORCE RESTORE — all sessions cleared")  # noqa: F821
    return {"status": "ok", "op": "duck_manager_force_restore"}


def _format_duck_report(report) -> str:
    """Markdown body of the duck manager status notification."""
    # A blank line before each section, so the headers never run together.
    lines = [
        f"**Ducking flag:** {report.get('ducking_flag', 'unknown')}",
        "",
        f"**Active sessions:** {report.get('active_sessions', 0)}",
    ]
    sessions = report.get("sessions") or {}
    for sid in sorted(sessions):
        s = sessions[sid]
        detail = f", {s.get('detail')}" if s.get("detail") else ""
        lines.append(f"- `{sid}`: {s.get('source', '?')}{detail}, {s.get('age_s', 0)} s old")
    lines.append("")
    lines.append(f"**Volume snapshot:** {report.get('snapshot_entries', 0)} entries")
    snapshot = report.get("snapshot") or {}
    for entity in sorted(snapshot):
        lines.append(f"- `{entity}` → {snapshot[entity]}")
    lines.append("")
    event = report.get("last_duck_event") or {}
    if event:
        text = f"**Last duck:** {event.get('source', '?')}"
        if event.get("detail"):
            text += f" ({event.get('detail')})"
        text += f", at {event.get('duck_time_iso') or '?'}"
        if event.get("restore_time_iso"):
            text += f", restored {event.get('restore_time_iso')} after {event.get('duration_s', 0)} s"
        else:
            text += ", not restored yet"
        lines.append(text)
    else:
        lines.append("**Last duck:** none since startup")
    return "\n".join(lines)


@service(supports_response="optional")  # noqa: F821
async def duck_manager_status(notify: bool = False):
    """
    yaml
    name: Duck Manager Status
    description: >-
      Debug — active sessions, snapshot, and flag state. With notify on,
      the report is also posted as a persistent notification, for callers
      that can't receive a response (the AI dashboard button).
    fields:
      notify:
        name: Notify
        description: "Also post the report as a persistent notification (the dashboard button sets this)"
        default: false
        selector:
          boolean: {}
    """
    if _is_test_mode():
        log.info("duck_manager [TEST]: would return status info")  # noqa: F821
        return {"status": "test_mode_skip"}

    async with _sessions_lock:
        sessions_copy = dict(_sessions)

    flag = "unknown"
    try:
        flag = state.get("sensor.ai_ducking_flag") or "unknown"  # noqa: F821
    except Exception:
        pass

    report = {
        "status": "ok",
        "op": "duck_manager_status",
        "active_sessions": len(sessions_copy),
        "sessions": {
            k: {
                "source": v["source"],
                "detail": v["detail"],
                "age_s": round(time.time() - v["created_at"]),
            }
            for k, v in sessions_copy.items()
        },
        "snapshot_entries": len(_volume_snapshot),
        "snapshot": dict(_volume_snapshot),
        "ducking_flag": flag,
        "last_duck_event": dict(_last_duck_event) if _last_duck_event else {},
    }
    if notify:
        try:
            await service.call(  # noqa: F821
                "persistent_notification", "create",
                title="Duck manager status",
                message=_format_duck_report(report),
                notification_id="duck_manager_status",
            )
        except Exception as exc:
            log.warning(f"duck_manager: status notification failed: {exc}")  # noqa: F821
    return report


# ── I-22: User Adjustment Marker ──────────────────────────────────────────────

@service(supports_response="only")  # noqa: F821
async def duck_manager_mark_user_adjusted(entity_id: str = "", detected: bool = False):
    """
    yaml
    name: Duck Manager Mark User Adjusted
    description: >-
      Mark a media player as user-adjusted during ducking.
      On restore, its volume will not be reset to the pre-duck level.
    fields:
      entity_id:
        name: Entity ID
        description: Media player entity that the user manually adjusted.
        required: true
        selector:
          entity:
            domain: media_player
      detected:
        name: Detected
        description: >-
          The caller only saw the volume change and can't tell who did it.
          Then a volume that the duck manager set itself is not marked.
        required: false
        default: false
        selector:
          boolean:
    """
    if _is_test_mode():
        log.info("duck_manager [TEST]: would mark %s as user-adjusted", entity_id)  # noqa: F821
        return {"status": "test_mode_skip"}

    if not entity_id:
        return {"status": "error", "op": "mark_user_adjusted",
                "error": "entity_id required"}

    # I-24: Resolve alias — if caller passed an MA entity (e.g. workshop_ma),
    # map it to the duck group entity (e.g. workshop_sonos).
    resolved_id = entity_id
    if entity_id in _reverse_aliases:
        resolved_id = _reverse_aliases[entity_id]
        log.info(  # noqa: F821
            f"duck_manager: mark_user_adjusted alias resolved "
            f"{entity_id} → {resolved_id}"
        )

    if detected:
        current = _capture_volume(entity_id)
        if current is None or _is_ours(resolved_id, current):
            return {"status": "noop", "op": "mark_user_adjusted",
                    "reason": "own_change", "entity_id": resolved_id}

    _user_adjusted_during_duck.add(resolved_id)
    if resolved_id != entity_id:
        _user_adjusted_during_duck.add(entity_id)

    log.info(  # noqa: F821
        f"duck_manager: marked {resolved_id} as user-adjusted "
        f"(total={len(_user_adjusted_during_duck)})"
    )
    return {"status": "ok", "op": "mark_user_adjusted",
            "entity_id": resolved_id}


# ── Duck Guard: Blueprint Snapshot Update ─────────────────────────────────────

# "optional", not "only": blueprints call it without asking for the reply, and "only"
# stops their whole run, even with continue_on_error (AP-61, AP-92).
@service(supports_response="optional")  # noqa: F821
async def duck_manager_update_snapshot(entity_id: str = "",
                                       volume_level: float = -1.0,
                                       detected: bool = False):
    """
    yaml
    name: Duck Manager Update Snapshot
    description: >-
      Update the duck snapshot for a media player so that when ducking
      restores, it restores to this volume instead of the stale pre-duck
      level.  Called by blueprints after media_player.volume_set when
      ducking is active.  Returns noop if not ducking or entity not in
      the current snapshot (not in duck group).
    fields:
      entity_id:
        name: Entity ID
        description: Media player whose snapshot volume to update.
        required: true
        selector:
          entity:
            domain: media_player
      volume_level:
        name: Volume Level
        description: New volume to store in the snapshot (0.0–1.0).
        required: true
        selector:
          number:
            min: 0
            max: 1
            step: 0.01
      detected:
        name: Detected
        description: >-
          The volume was read from the speaker, not chosen. Then a volume that
          the duck manager set itself is not stored.
        required: false
        default: false
        selector:
          boolean:
    """
    # Returns: {status, op, entity_id?, old_volume?, new_volume?, reason?, error?}
    if _is_test_mode():
        log.info("duck_manager [TEST]: would update snapshot for %s vol=%.2f", entity_id, volume_level)  # noqa: F821
        return {"status": "test_mode_skip"}

    if not entity_id or volume_level < 0:
        return {"status": "error", "op": "update_snapshot",
                "error": "entity_id and volume_level required"}

    # Not currently ducking — nothing to update
    async with _sessions_lock:
        active = len(_sessions) > 0

    if not active:
        return {"status": "noop", "op": "update_snapshot",
                "reason": "not_ducking"}

    # I-24: Resolve alias — if caller passed an MA entity (e.g. workshop_ma),
    # map it to the duck group entity (e.g. workshop_sonos).
    resolved_id = entity_id
    if entity_id in _reverse_aliases:
        resolved_id = _reverse_aliases[entity_id]
        log.info(  # noqa: F821
            f"duck_manager: update_snapshot alias resolved "
            f"{entity_id} → {resolved_id}"
        )

    if detected and _is_ours(resolved_id, float(volume_level)):
        return {"status": "noop", "op": "update_snapshot",
                "reason": "own_change", "entity_id": entity_id}

    # Entity not in snapshot — not part of duck group, nothing to update
    with _lock:
        if resolved_id not in _volume_snapshot:
            return {"status": "noop", "op": "update_snapshot",
                    "reason": "entity_not_in_snapshot",
                    "entity_id": entity_id}
        old_vol = _volume_snapshot[resolved_id]
        _volume_snapshot[resolved_id] = float(volume_level)
    await _save_snapshot()

    log.info(  # noqa: F821
        f"duck_manager: duck guard updated snapshot for {resolved_id} "
        f"({old_vol:.2f} → {float(volume_level):.2f})"
        f"{' (via alias ' + entity_id + ')' if resolved_id != entity_id else ''}"
    )
    return {"status": "ok", "op": "update_snapshot",
            "entity_id": resolved_id,
            "old_volume": old_vol,
            "new_volume": float(volume_level)}


# ── Watchdog ──────────────────────────────────────────────────────────────────

@time_trigger("cron(* * * * *)")  # noqa: F821
async def _duck_watchdog():
    """Check for stale sessions and force-restore if needed."""
    timeout = _get_watchdog_timeout()
    now = time.time()
    stale = []

    async with _sessions_lock:
        for sid, info in _sessions.items():
            age = now - info["created_at"]
            if age > timeout:
                stale.append((sid, info["source"], info["detail"], age))

    if not stale:
        return

    log.warning(  # noqa: F821
        f"duck_manager: watchdog found {len(stale)} stale sessions, "
        f"force-restoring"
    )

    await _clear_all_sessions()
    _sat_sessions.clear()
    await _restore_and_verify()
    await _clear_snapshot()
    await _update_status()

    try:
        detail_str = ", ".join(
            f"{s[1]}:{s[2]} ({s[3]:.0f}s)" for s in stale
        )
        await service.call(  # noqa: F821
            "persistent_notification", "create",
            title="Duck Manager Watchdog",
            message=f"Force-restored {len(stale)} stale session(s): {detail_str}",
            notification_id="duck_manager_watchdog",
        )
    except Exception:
        pass


# ── Startup ───────────────────────────────────────────────────────────────────

@time_trigger("startup")  # noqa: F821
async def _duck_manager_startup():
    """Initialize duck manager. Crash recovery from snapshot file."""
    # _was_playing must be global too: assigned as a local, the paused players
    # it lists were never resumed by _restore_and_verify (fixed v1.1.14).
    global _volume_snapshot, _was_playing

    _ensure_result_entity_name(force=True)

    # Crash recovery: restore from snapshot if present
    snapshot = await _load_snapshot()
    if snapshot:
        # Popped first, so an old flat-format snapshot never treats it as a volume.
        saved_at = snapshot.pop("saved_at", None)
        sent = snapshot.pop("sent", None)
        try:
            age = time.time() - float(saved_at)
        except (TypeError, ValueError):
            age = None
        # Handle both old format (flat dict) and new format (nested dict)
        if "volumes" in snapshot:
            _volume_snapshot = snapshot.get("volumes", {})
            _was_playing = snapshot.get("was_playing", {})
        else:
            _volume_snapshot = snapshot  # backward compat with old format
        if _was_playing and (age is None or age > SNAPSHOT_RESUME_MAX_AGE_S):
            age_txt = "of unknown age" if age is None else f"{age / 60:.0f} min old"
            log.warning(  # noqa: F821
                f"duck_manager: crash recovery — snapshot is {age_txt}; "
                f"restoring volumes but not resuming {list(_was_playing.keys())}"
            )
            _was_playing = {}
        log.warning(  # noqa: F821
            f"duck_manager: crash recovery — restoring "
            f"{len(_volume_snapshot)} volumes"
        )
        # What we had set before the restart. Files from before 2026-12-20
        # don't say; then it was the duck or the announcement level.
        announce_players = _get_announcement_players()
        for entity_id in _volume_snapshot:
            level = (sent or {}).get(entity_id)
            if level is None:
                level = (_get_announcement_volume() if entity_id in announce_players
                         else _get_duck_volume())
            _note_sent(entity_id, level)
        await _restore_and_verify()

    # Clear stale state
    await _clear_all_sessions()
    _sat_sessions.clear()
    await _clear_snapshot()

    try:
        state.set("sensor.ai_ducking_flag", "off",  # noqa: F821
                  new_attributes={"icon": "mdi:duck", "friendly_name": "AI Ducking Flag"})
    except Exception:
        pass

    # I-24: Discover volume aliases (MA ↔ native speaker entities)
    await _load_volume_aliases()

    # Register satellite triggers dynamically from config
    global _satellite_triggers
    satellites = _get_duck_satellites()
    _satellite_triggers = [_satellite_trigger_factory(sat) for sat in satellites]
    log.warning(  # noqa: F821
        f"duck_manager: registered {len(_satellite_triggers)} satellite "
        f"triggers: {satellites}"
    )

    _set_result("idle", op="startup", sessions=0, snapshot_entries=0)
    log.info("duck_manager.py loaded — idle")  # noqa: F821
