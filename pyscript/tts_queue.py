"""DC-3/DC-10/DC-11: Centralized TTS Queue Manager and Audio Pipeline.

Routes all TTS speech and media playback through a priority queue with
presence-aware speaker targeting, automatic ducking on supported speakers,
volume management, broadcast mode, and higher-priority preemption. Tracks
TTS character counts and per-agent costs for the budget system.
"""
import asyncio
import hashlib
import json
import re
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from shared_utils import build_result_entity_name

# =============================================================================
# TTS Queue Manager — Centralized Audio Pipeline (DC-3, DC-10, DC-11)
# =============================================================================
# All TTS and audio playback routes through this module:
#   priority queue → presence-aware speaker targeting
#
# Playback:
#   TTS  — tts.speak (voice entity + media_player target)
#   Media — media_player.play_media (audio files)
#   Volume — media_player.volume_set before playback if specified; on Sonos the
#            announcement carries its own volume and the speaker's stays put
#   Broadcast — iterates ALL_SPEAKERS, calls tts.speak per speaker
#   Announce/ducking is automatic on supported speakers (Sonos, etc.)
#
# Preemption:
#   Higher-priority item → media_stop on current speaker, flag breaks sleep.
#   Preempted item is NOT re-queued (truncated, not retried).
#
# Phone calls:
#   Everything but an emergency is held while somebody is on the phone and
#   played after the call, unless it is too old by then (max_age_minutes).
#   Held, dropped and skipped items report completed=False with a reason:
#   never report something as spoken that nobody has heard.
# =============================================================================

# Log policy: log.info for user-visible events, startup, errors.
# Routine per-call tracing uses log.debug — enable via Logger integration.

CACHE_DIR = Path("/config/www/tts_cache")
HA_TTS_DIR = Path("/config/tts")
RESULT_ENTITY = "sensor.ai_tts_queue_status"
PLAYBACK_SETTLE_DELAY = 0.3      # hardware timing — keep as constant
FEATURE_ANNOUNCE = 1048576       # MediaPlayerEntityFeature.MEDIA_ANNOUNCE (512 is PLAY_MEDIA)
# A satellite that has been playing longer than this plays music, not speech.
# Longest speech on one in 10 days of history (2026-12-20): 18 s.
SPEECH_MAX_SECONDS = 60.0

PRIORITY_EMERGENCY = 0
PRIORITY_ALERT = 1
PRIORITY_NORMAL = 2
PRIORITY_LOW = 3
PRIORITY_AMBIENT = 4
DEFAULT_MAX_AGE_MINUTES = 15.0  # until input_number.ai_tts_max_age_minutes exists


# ── Helper-reading utilities ─────────────────────────────────────────────────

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

def _helper_str(entity_id: str, default: str) -> str:
    try:
        val = state.get(entity_id)  # noqa: F821
        if val and val not in ("unknown", "unavailable", ""):
            return str(val)
    except Exception:
        pass
    return default


# ── Dynamic constants (read from helpers, with safe defaults) ────────────────

def _get_playback_buffer(): return _helper_float("input_number.ai_tts_playback_buffer", 0.5)
def _get_poll_interval(): return _helper_float("input_number.ai_tts_poll_interval", 0.25)
def _get_max_timeout(): return _helper_float("input_number.ai_tts_max_timeout", 30.0)
def _get_post_buffer(): return _helper_float("input_number.ai_tts_post_buffer", 0.3)
def _get_max_ambient(): return _helper_int("input_number.ai_tts_max_ambient", 3)
def _get_default_duration(): return _helper_float("input_number.ai_tts_default_duration", 5.0)
def _get_generation_buffer(): return _helper_float("input_number.ai_tts_generation_buffer", 2.0)
def _get_fallback_tts_voice(): return _helper_str("input_text.ai_default_tts_voice", "tts.home_assistant_cloud")


# ── Dynamic voice/agent utilities (replace hardcoded maps) ───────────────────

def _is_elevenlabs_voice(voice: str) -> bool:
    return "elevenlabs" in (voice or "").lower()

# ── Dynamic remap: built from config entries at load time ──
# Maps old per-character TTS entities → (hacs_entity, profile_name, agent_name)
# by matching voice IDs between official entries and HACS profiles.
# Also builds UUID → profile_name reverse map for callers that pass raw voice IDs.
_TTS_ENTITY_REMAP = {}
_PROFILE_TO_AGENT = {}
_VOICE_UUID_TO_PROFILE = {}

@pyscript_executor  # noqa: F821
def _build_tts_remap_sync():
    """Read config entries to build old-entity → HACS-profile remap dynamically."""
    import json as _json
    remap = {}
    profile_to_agent = {}
    uuid_to_profile = {}
    # Load profile→agent map (shared with HACS component)
    _mood_map = {}
    try:
        with open("/config/pyscript/voice_mood_profile_map.json", "r") as f:
            _mood_map = _json.load(f)
    except Exception:
        pass
    try:
        with open("/config/.storage/core.config_entries", "r") as f:
            data = _json.load(f)
        entries = data.get("data", {}).get("entries", [])
        # Collect HACS custom TTS profiles: voice_id → profile_name
        vid_to_profile = {}
        for entry in entries:
            if entry.get("domain") == "elevenlabs_custom_tts":
                for pname, pdata in entry.get("options", {}).get("voice_profiles", {}).items():
                    vid = pdata.get("voice", "")
                    if vid:
                        vid_to_profile[vid] = pname
                        uuid_to_profile[vid] = pname
                        agent = _mood_map.get(pname.lower().strip(), pname.split(" - ")[0].split()[0].lower())
                        profile_to_agent[pname.lower()] = agent
        # Collect official ElevenLabs entries and resolve via entity registry
        entry_id_to_vid = {}
        for entry in entries:
            if entry.get("domain") != "elevenlabs":
                continue
            vid = entry.get("options", {}).get("voice") or entry.get("data", {}).get("voice", "")
            if vid and entry.get("entry_id"):
                entry_id_to_vid[entry["entry_id"]] = vid
        # Resolve entry_ids to entity_ids via entity registry
        entity_remap = {}
        try:
            with open("/config/.storage/core.entity_registry", "r") as f:
                ereg = _json.load(f)
            for ent in ereg.get("data", {}).get("entities", []):
                if ent.get("platform") != "elevenlabs":
                    continue
                if not ent.get("entity_id", "").startswith("tts."):
                    continue
                cid = ent.get("config_entry_id", "")
                vid = entry_id_to_vid.get(cid)
                if vid and vid in vid_to_profile:
                    pname = vid_to_profile[vid]
                    agent = _mood_map.get(pname.lower().strip(), pname.split(" - ")[0].split()[0].lower())
                    entity_remap[ent["entity_id"]] = ("tts.elevenlabs_custom_tts", pname, agent)
        except Exception:
            pass
        return entity_remap, profile_to_agent, uuid_to_profile
    except Exception:
        return {}, {}, {}

async def _build_tts_remap() -> tuple:
    """Async wrapper — @pyscript_executor handles threading automatically."""
    return _build_tts_remap_sync()

def _voice_to_agent(voice: str, voice_id: str = "", agent: str = "") -> str:
    """Extract agent name from explicit param, profile name, or TTS entity convention."""
    if agent:
        return agent
    # Check remap dict (old entity → agent)
    remap = _TTS_ENTITY_REMAP.get(voice)
    if remap:
        return remap[2]
    # Profile name → agent (HACS custom TTS path)
    if voice_id:
        agent_match = _PROFILE_TO_AGENT.get(voice_id.lower())
        if agent_match:
            return agent_match
    # Legacy: extract from entity naming convention
    if not voice:
        return "unknown"
    parts = voice.replace("tts.", "").split("_")
    # Convention: tts.elevenlabs_{name}_text_to_speech
    for i, p in enumerate(parts):
        if p == "text" and i > 0:
            name = parts[i-1] if parts[i-1] != "elevenlabs" else parts[0]
            if name not in ("text", "to", "speech", "tts"):
                return name
    return "unknown"

# ── Tool-narration sanitization patterns ────────────────────────────────────
# LLMs sometimes narrate their tool calls instead of executing silently.
# These regexes strip leaked function names, JSON fragments, and narration.
_TOOL_FUNC_NAMES = (
    "execute_services|stop_radio|shut_up|pause_media|web_search|"
    "memory_tool|handoff_agent|escalate_action|end_conversation|"
    "agent_interaction_log|save_user_preference|"
    "email_clear_count|focus_guard_mark_meal|focus_guard_snooze|"
    "schedule_optimal_timing|memory_related|memory_link|memory_archive_search"
)
_SANITIZE_PATTERNS = None


@pyscript_compile  # noqa: F821
def _build_sanitize_patterns():
    """Build sanitize patterns using native Python (re.compile blocked in sandbox)."""
    import re as _re
    func_names = _TOOL_FUNC_NAMES
    return [
        # "I'll call execute_services" / "using the memory_tool function now" / etc.
        _re.compile(
            r"(?:i(?:'ll| will| am going to| need to)?|let me|calling|using"
            r"(?:\s+the)?)\s+(?:call(?:ing)?|us(?:e|ing)|invok(?:e|ing)|"
            r"runn?(?:ing)?|execut(?:e|ing)|trigger(?:ing)?)"
            r"(?:\s+the)?\s+(?:" + func_names + r")\b[^.!?]*[.!?]?",
            _re.IGNORECASE,
        ),
        # "Calling handoff_agent..." / "Using web_search now..."
        _re.compile(
            r"\b(?:calling|using|invoking|running|executing|triggering)"
            r"(?:\s+the)?\s+(?:" + func_names + r")\b[^.!?]*[.!?]?",
            _re.IGNORECASE,
        ),
        # Bare function names spoken mid-sentence: "...the execute_services to..."
        _re.compile(
            r"\b(?:" + func_names + r")\s*(?:function|tool|service)?\b",
            _re.IGNORECASE,
        ),
        # JSON object fragments: {"key": "value", ...}
        _re.compile(r'\{[^{}]*"[^"]*"\s*:\s*[^{}]*\}'),
        # Stray parameter-like fragments: param_name="value"
        _re.compile(r'\b\w+_\w+\s*=\s*"[^"]*"'),
        # ── Entity ID leakage ─────────────────────────────────────────────────
        # HA entity IDs spoken aloud: "light.living_room", "input_boolean.ai_foo"
        _re.compile(
            r'\b(?:light|switch|sensor|binary_sensor|media_player|input_boolean'
            r'|input_number|input_select|input_text|input_datetime|input_button'
            r'|script|automation|climate|cover|fan|lock|vacuum|person|zone'
            r'|weather|calendar|camera|number|select|button|timer|counter'
            r'|group|scene|remote|siren|update|event|text|image|notify'
            r'|device_tracker|tts|stt|assist_satellite|conversation'
            r'|pyscript)\.[a-z][a-z0-9_]*\b',
            _re.IGNORECASE,
        ),
        # ── Parameter / schema narration ──────────────────────────────────────
        # "with target quark and reason user_request"
        _re.compile(
            r'\bwith\s+(?:target|reason|operation|action_type|agent_name'
            r'|topic|query|key|value|scope|category|user|clip)\s+'
            r'(?:"[^"]*"|[a-z_]+)\b[^.!?]*[.!?]?',
            _re.IGNORECASE,
        ),
        # "the parameters are..." / "passing parameters..."
        _re.compile(
            r'\b(?:the\s+)?(?:parameters?|arguments?|payload|schema|spec)\s+'
            r'(?:are|is|include|contain|being|were|was)\b[^.!?]*[.!?]?',
            _re.IGNORECASE,
        ),
        # "function call" / "tool call" / "service call" narration
        _re.compile(
            r'\b(?:function|tool|service)\s+(?:call(?:ed|ing|s)?|definition'
            r'|schema|spec|invocation|execution|result)\b[^.!?]*[.!?]?',
            _re.IGNORECASE,
        ),
        # "type: object" / "type: string" — YAML schema fragments
        _re.compile(
            r'\btype:\s*(?:object|string|array|integer|boolean|number)\b',
            _re.IGNORECASE,
        ),
        # ── Email / web artifact catch-all (Layer 3 sanitization) ────────────
        # URLs: http(s), ftp, mailto, bare www
        _re.compile(r'https?://[^\s<>")\]]+', _re.IGNORECASE),
        _re.compile(r'ftp://[^\s<>")\]]+', _re.IGNORECASE),
        _re.compile(r'mailto:[^\s<>")\]]+', _re.IGNORECASE),
        _re.compile(r'\bwww\.[^\s<>")\]]+', _re.IGNORECASE),
        # Tracking query parameters (?utm_source=..., &fbclid=..., etc.)
        _re.compile(r'[?&](?:utm_\w+|fbclid|gclid|mc_[a-z]+|_hsenc|_hsmi|oly_\w+|vero_\w+|s_cid|mkt_tok)=[^\s&]*', _re.IGNORECASE),
        # Email headers narrated verbatim
        _re.compile(r'\b(?:Content-Type|Content-Transfer-Encoding|Content-Disposition|MIME-Version|charset|boundary)\s*[:=][^\n.!?]*[.!?]?', _re.IGNORECASE),
        # Base64 blobs (40+ chars, stricter than Layer 1)
        _re.compile(r'[A-Za-z0-9+/=]{40,}'),
        # Hex color codes (#FFFFFF, #FFF)
        _re.compile(r'#[0-9a-fA-F]{6}\b'),
        _re.compile(r'#[0-9a-fA-F]{3}\b'),
        # CSS property:value pairs
        _re.compile(r'\b(?:font-family|font-size|line-height|color|background-color|background|display|margin|padding|border|text-align|text-decoration|vertical-align|width|height|max-width|min-width)\s*:\s*[^;}{.!?]+[;]?', _re.IGNORECASE),
        # Footer phrases
        _re.compile(r'\b(?:unsubscribe|privacy\s+policy|all\s+rights\s+reserved|view\s+in\s+(?:your\s+)?browser)\b[^.!?]*[.!?]?', _re.IGNORECASE),
        _re.compile(r'\bcopyright\s+(?:©\s*)?\d{4}[^.!?]*[.!?]?', _re.IGNORECASE),
        _re.compile(r'©\s*\d{4}[^.!?]*[.!?]?'),
        _re.compile(r'\bsent\s+from\s+my\s+(?:iphone|ipad|galaxy|android|samsung)\b[^.!?]*[.!?]?', _re.IGNORECASE),
        # Empty parentheses left from stripped URLs
        _re.compile(r'\(\s*\)'),
        # ── Whitespace / punctuation cleanup (moved from bare re.sub calls) ──
        _re.compile(r'\s{2,}'),
        _re.compile(r'^[,;.\s]+'),
    ]


@pyscript_compile  # noqa: F821
def _sanitize_tool_narration_compiled(text: str, patterns: list) -> str:
    """Apply sanitize patterns and clean up whitespace (native Python)."""
    # All patterns except the last two are content patterns
    # Last two are: multi-space collapse and leading-punctuation strip
    content_patterns = patterns[:-2]
    ws_pattern = patterns[-2]
    lead_pattern = patterns[-1]
    for pat in content_patterns:
        text = pat.sub("", text)
    text = ws_pattern.sub(" ", text).strip()
    text = lead_pattern.sub("", text).strip()
    return text or None


def _sanitize_tool_narration(text: str) -> str:
    """Strip leaked tool/function narration from LLM speech text."""
    global _SANITIZE_PATTERNS
    if _SANITIZE_PATTERNS is None:
        _SANITIZE_PATTERNS = _build_sanitize_patterns()
    return _sanitize_tool_narration_compiled(text, _SANITIZE_PATTERNS)

# ── Dynamic Speaker Cache ────────────────────────────────────────────────────
# Populated lazily from: helper JSON → fallback.
# Structure:
#   zone_speaker_map:  dict[zone_name → list[media_player entity_id]]  (ranked)
#   zone_priority:     list[zone_name]  (scan order for presence)
#   all_speakers:      list[media_player entity_id]
# The presence sensor for each zone is NOT cached: _zone_presence_entities()
# reads entity_config.yaml fp2_zones from sensor.ai_zone_map on every call.
_speaker_cache: dict | None = None


_queue: list[dict] = []
_deferred_queue: list[dict] = []  # I-30: items deferred during phone calls
_queue_lock = threading.Lock()
_processing = False
_processing_started_at: float = 0.0
_last_item_completed_at: float = 0.0
_current_item: dict | None = None
_preempted = False
_pre_queue_playing: dict = {}  # entity_id → True if was playing before queue started
# Speaker types, from the entity registry at startup (_discover_speaker_types_sync)
_satellite_players: set = set()  # ESPHome players and their Music Assistant twins
_sonos_players: set = set()
result_entity_name: dict[str, str] = {}


def _ensure_result_entity_name(force: bool = False) -> None:
    global result_entity_name
    if force or not result_entity_name:
        result_entity_name = build_result_entity_name(RESULT_ENTITY)

def _set_result(state_value: str = "ok", **attrs: Any) -> None:
    _ensure_result_entity_name()
    attrs.update(result_entity_name)
    state.set(RESULT_ENTITY, value=state_value, new_attributes=attrs)  # noqa: F821


# ── Speaker Discovery ────────────────────────────────────────────────────────

SPEAKER_CONFIG_FILE = "/config/pyscript/tts_speaker_config.json"


@pyscript_executor  # noqa: F821
def _load_speaker_config_sync(config_file: str) -> dict:
    """Load zone→speaker map from JSON config file (sync).

    File format:
      {"zone_speaker_map": {"workshop": ["media_player.sonos"], ...}}
    Values can be a single string or a ranked list. Always normalizes to lists.
    """
    import json as _json
    try:
        with open(config_file, "r") as fh:
            data = _json.loads(fh.read())
        raw = data.get("zone_speaker_map", {})
        result = {}
        for zone, speakers in raw.items():
            if isinstance(speakers, list):
                result[zone] = speakers
            else:
                result[zone] = [speakers]
        return result
    except Exception:
        return {}


async def _load_speaker_config(config_file: str) -> dict:
    """Async wrapper — @pyscript_executor handles thread dispatch."""
    return _load_speaker_config_sync(config_file)


@pyscript_executor  # noqa: F821
def _write_speaker_config_sync(config_file: str, zone_speaker_map: dict) -> bool:
    """Write zone→speaker map to JSON config file, preserving speaker_options (sync)."""
    import json as _json
    try:
        # Read existing file to preserve speaker_options
        existing_data = {}
        try:
            with open(config_file, "r") as fh:
                existing_data = _json.loads(fh.read())
        except Exception:
            pass
        data = {"zone_speaker_map": zone_speaker_map}
        if "speaker_options" in existing_data:
            data["speaker_options"] = existing_data["speaker_options"]
        with open(config_file, "w") as fh:
            fh.write(_json.dumps(data, indent=2))
        return True
    except Exception:
        return False


async def _write_speaker_config(config_file: str, zone_speaker_map: dict) -> bool:
    """Async wrapper — @pyscript_executor handles thread dispatch."""
    return _write_speaker_config_sync(config_file, zone_speaker_map)


ENTITY_REGISTRY_FILE = "/config/.storage/core.entity_registry"


@pyscript_executor  # noqa: F821
def _discover_speakers_from_registry_sync(registry_file: str) -> dict:
    """Read HA entity registry storage file for media_player speakers with area_id (sync).

    Returns dict[area_id → list[entity_id]] for speakers assigned to areas.
    """
    import json as _json
    discovered = {}
    try:
        with open(registry_file, "r") as fh:
            data = _json.loads(fh.read())
        entities = data.get("data", {}).get("entities", [])
        for entry in entities:
            if (
                entry.get("entity_id", "").startswith("media_player.")
                and entry.get("area_id")
                and not entry.get("disabled_by")
                and entry.get("original_device_class") == "speaker"
            ):
                area = entry["area_id"]
                entity = entry["entity_id"]
                if area not in discovered:
                    discovered[area] = []
                discovered[area].append(entity)
    except Exception:
        pass
    return discovered


async def _discover_speakers_from_registry(registry_file: str) -> dict:
    """Async wrapper — @pyscript_executor handles thread dispatch."""
    return _discover_speakers_from_registry_sync(registry_file)


@pyscript_executor  # noqa: F821
def _discover_speaker_types_sync(registry_file: str) -> dict:
    """Sort the media_player entities whose "playing" means something special (sync).

    satellites: players on the esphome platform, plus the Music Assistant
        entity of the same device (its unique_id is the ESPHome entity ID).
        Their state follows announcements too (playing -> idle when the audio
        really ends), so "playing" can be speech or music.
    sonos: announcements are a separate layer there and never change the
        state, so "playing" is always music, and each announcement can have a
        volume of its own.
    """
    import json as _json
    satellites = set()
    sonos = set()
    ma_players = {}
    try:
        with open(registry_file, "r") as fh:
            data = _json.loads(fh.read())
    except Exception:
        return {"satellites": [], "sonos": []}
    for entry in data.get("data", {}).get("entities", []):
        eid = entry.get("entity_id", "")
        if not eid.startswith("media_player.") or entry.get("disabled_by"):
            continue
        platform = entry.get("platform")
        if platform == "esphome":
            satellites.add(eid)
        elif platform == "sonos":
            sonos.add(eid)
        elif platform == "music_assistant":
            ma_players[eid] = entry.get("unique_id")
    for eid, unique_id in ma_players.items():
        if unique_id in satellites:
            satellites.add(eid)
    return {"satellites": sorted(satellites), "sonos": sorted(sonos)}


async def _rebuild_speaker_config() -> dict:
    """Scan entity registry for area-assigned speakers, merge with
    existing config file, and write back. Returns rebuild summary.

    Discovery: queries HA entity registry API for media_player entities
    with device_class=speaker and area_id set.
    Registry speakers are inserted at the top of each zone's ranked list.
    Existing file entries for zones without a registry speaker are preserved.
    """
    global _speaker_cache

    # 1. Discover speakers from entity registry storage file
    discovered = await _discover_speakers_from_registry(ENTITY_REGISTRY_FILE)

    # 2. Load existing config file as baseline
    existing = await _load_speaker_config(SPEAKER_CONFIG_FILE)

    # 3. Merge: registry speakers go to top of list, existing preserved
    merged = dict(existing)
    for area_id, speakers in discovered.items():
        if area_id in merged:
            # Prepend registry speakers, dedup
            current = merged[area_id]
            new_list = list(speakers)
            for s in current:
                if s not in new_list:
                    new_list.append(s)
            merged[area_id] = new_list
        else:
            merged[area_id] = speakers

    # 4. If nothing at all, log error and return empty
    #    (no hardcoded fallback — config file or registry must provide data)
    if not merged:
        log.error(  # noqa: F821
            "tts_queue: rebuild produced empty config — "
            "no speakers in registry or config file"
        )
        _speaker_cache = None
        return {
            "status": "empty", "op": "rebuild_speaker_config",
            "existing_zones": 0, "discovered_zones": 0,
            "merged_zones": 0, "written": False,
        }

    # 5. Write back (only when we have real data)
    write_ok = await _write_speaker_config(SPEAKER_CONFIG_FILE, merged)

    # 6. Invalidate caches so next call picks up new config
    _speaker_cache = None

    summary = {
        "status": "ok" if write_ok else "write_failed",
        "op": "rebuild_speaker_config",
        "existing_zones": len(existing),
        "discovered_zones": len(discovered),
        "merged_zones": len(merged),
        "written": write_ok,
    }

    log.info(  # noqa: F821
        f"tts_queue: speaker config rebuilt — "
        f"{len(existing)} existing, {len(discovered)} discovered, "
        f"{len(merged)} merged, written={write_ok}"
    )

    return summary


def _normalize_speaker(s: str) -> str:
    """Ensure speaker entity_id has media_player. prefix."""
    if s and "." not in s:
        return f"media_player.{s}"
    return s


SPEAKER_MAP_ENTITY = "sensor.ai_tts_speaker_map"


def _publish_speaker_map() -> None:
    """Publish the loaded speaker cache on sensor.ai_tts_speaker_map.

    Blueprint templates can't read tts_speaker_config.json, so the speakers
    the queue announces on are published here: `speakers` (each once, in zone
    priority order, keeping each zone's ranking), `zone_speaker_map` and
    `zone_priority`. alexa_on_demand_briefing uses `speakers` as the default
    candidates for its Echo area match. Called after every cache load, so the
    sensor always matches what the queue routes with.
    """
    if not _speaker_cache:
        return
    zone_map = _speaker_cache.get("zone_speaker_map") or {}
    priority = list(_speaker_cache.get("zone_priority") or [])
    zones = priority + [z for z in zone_map if z not in priority]
    ordered = []
    for zone in zones:
        for s in zone_map.get(zone, []):
            s = _normalize_speaker(s)
            if s and s not in ordered:
                ordered.append(s)
    try:
        state.set(  # noqa: F821
            SPEAKER_MAP_ENTITY, len(ordered),
            new_attributes={
                "speakers": ordered,
                "zone_speaker_map": zone_map,
                "zone_priority": priority,
                "friendly_name": "AI TTS Speaker Map",
                "icon": "mdi:speaker-multiple",
            },
        )
    except Exception as exc:
        log.warning(f"tts_queue: speaker map publish failed: {exc}")  # noqa: F821


async def _ensure_speaker_cache() -> None:
    """Lazy-load speaker/zone mappings.

    Priority: JSON config file → entity registry discovery.
    Zone priority from helper CSV → derived from zone_speaker_map keys.
    FP2 zones auto-discovered from zone_speaker_map keys.
    """
    global _speaker_cache
    if _speaker_cache is not None:
        return

    try:
        # 1. Load zone→speaker from JSON config file
        zone_speaker_map = await _load_speaker_config(SPEAKER_CONFIG_FILE)

        # 2. If still empty, log error — no hardcoded fallback
        if not zone_speaker_map:
            log.error(  # noqa: F821
                "tts_queue: no speaker mappings found in config file — "
                "run tts_rebuild_speaker_config or populate "
                "tts_speaker_config.json"
            )

        # 3. Load zone priority order from helper CSV
        priority_raw = state.get(  # noqa: F821
            "input_text.ai_tts_zone_priority"
        ) or ""
        if priority_raw and priority_raw not in ("unknown", "unavailable", ""):
            zone_priority = [
                z.strip() for z in priority_raw.split(",") if z.strip()
            ]
        else:
            # Derive from zone_speaker_map keys if no helper
            zone_priority = list(zone_speaker_map.keys()) if zone_speaker_map else []

        # 4. Derive ALL_SPEAKERS from unique speakers across all zones
        #    (zone presence sensors are read per call: _zone_presence_entities)
        seen = {}
        for speakers in zone_speaker_map.values():
            for s in speakers:
                if s not in seen:
                    seen[s] = True
        all_speakers = list(seen.keys())
        if not all_speakers:
            log.error(  # noqa: F821
                "tts_queue: no speakers discovered — "
                "all_speakers is empty"
            )

        _speaker_cache = {
            "zone_speaker_map": zone_speaker_map,
            "zone_priority": zone_priority,
            "all_speakers": all_speakers,
        }

        log.info(  # noqa: F821
            f"tts_queue: loaded {len(zone_speaker_map)} zone→speaker mappings, "
            f"{len(zone_priority)} priority zones, "
            f"{len(all_speakers)} speakers"
        )
        _publish_speaker_map()
    except Exception as exc:
        log.error(  # noqa: F821
            f"tts_queue: speaker cache load failed: {exc}"
        )
        _speaker_cache = {
            "zone_speaker_map": {},
            "zone_priority": [],
            "all_speakers": [],
        }


# ── Cache Functions ───────────────────────────────────────────────────────────

@pyscript_executor  # noqa: F821
def _cache_key_sync(text: str, voice: str) -> str:
    return hashlib.sha256(f"{voice}:{text}".encode("utf-8")).hexdigest()[:16]

@pyscript_executor  # noqa: F821
def _cache_check_sync(key: str) -> dict | None:
    mp3 = CACHE_DIR / f"{key}.mp3"
    meta = CACHE_DIR / f"{key}.json"
    if not mp3.exists() or not meta.exists():
        return None
    try:
        with open(meta, "r") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None

@pyscript_compile  # noqa: F821
def _cache_save_sync(key: str, source_path: str, duration: float, hint: str) -> bool:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, str(CACHE_DIR / f"{key}.mp3"))
        with open(CACHE_DIR / f"{key}.json", "w") as f:
            json.dump({"duration": duration, "hint": hint, "created": datetime.now().isoformat()}, f)
        return True
    except OSError:
        return False

@pyscript_executor  # noqa: F821
def _cache_cleanup_daily_sync() -> int:
    removed = 0
    today = datetime.now().date()
    if not CACHE_DIR.exists():
        return 0
    for meta_path in CACHE_DIR.glob("*.json"):
        try:
            with open(meta_path, "r") as f:
                data = json.load(f)
            if data.get("hint") != "daily":
                continue
            if datetime.fromisoformat(data["created"]).date() < today:
                meta_path.with_suffix(".mp3").unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
                removed += 1
        except (json.JSONDecodeError, OSError, KeyError, ValueError):
            continue
    return removed

@pyscript_executor  # noqa: F821
def _cache_cleanup_expired_sync(max_age_days: int = 30, static_max_age_days: int = 90) -> int:
    removed = 0
    now = datetime.now()
    if not CACHE_DIR.exists():
        return 0
    for meta_path in CACHE_DIR.glob("*.json"):
        try:
            with open(meta_path, "r") as f:
                data = json.load(f)
            hint = data.get("hint", "none")
            if hint == "static":
                cutoff = now - timedelta(days=static_max_age_days)
            elif hint == "session":
                cutoff = now - timedelta(hours=4)
            else:
                cutoff = now - timedelta(days=max_age_days)
            created = datetime.fromisoformat(data["created"])
            if created < cutoff:
                meta_path.with_suffix(".mp3").unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
                removed += 1
        except (json.JSONDecodeError, OSError, KeyError, ValueError):
            continue
    return removed

@pyscript_executor  # noqa: F821
def _cache_evict_by_size_sync(max_size_mb: int = 500, protect_age_hours: float = 1.0) -> int:
    """LRU eviction: remove oldest cache entries when total size exceeds cap."""
    if not CACHE_DIR.exists():
        return 0
    now = datetime.now()
    protect_cutoff = now - timedelta(hours=protect_age_hours)
    entries = []
    total_size = 0
    for meta_path in CACHE_DIR.glob("*.json"):
        try:
            mp3_path = meta_path.with_suffix(".mp3")
            if not mp3_path.exists():
                continue
            with open(meta_path, "r") as f:
                data = json.load(f)
            mp3_size = mp3_path.stat().st_size
            total_size += mp3_size
            entries.append({
                "meta": meta_path,
                "mp3": mp3_path,
                "size": mp3_size,
                "created": datetime.fromisoformat(data["created"]),
            })
        except (json.JSONDecodeError, OSError, KeyError, ValueError):
            continue
    max_bytes = max_size_mb * 1024 * 1024
    if total_size <= max_bytes:
        return 0
    # Sort oldest first for LRU eviction
    entries.sort(key=lambda e: e["created"])
    evicted = 0
    for entry in entries:
        if total_size <= max_bytes:
            break
        # Skip entries younger than protection window
        if entry["created"] >= protect_cutoff:
            continue
        try:
            entry["mp3"].unlink(missing_ok=True)
            entry["meta"].unlink(missing_ok=True)
            total_size -= entry["size"]
            evicted += 1
        except OSError:
            continue
    return evicted

@pyscript_executor  # noqa: F821
def _ha_tts_cleanup_sync(max_age_days: int = 30, protect_age_hours: float = 1.0) -> int:
    """Age-based cleanup of HA's native TTS cache (/config/tts/).
    No metadata files — uses file mtime for age determination."""
    if not HA_TTS_DIR.exists():
        return 0
    now = datetime.now()
    cutoff = now - timedelta(days=max_age_days)
    protect_cutoff = now - timedelta(hours=protect_age_hours)
    removed = 0
    for f in HA_TTS_DIR.iterdir():
        if not f.is_file():
            continue
        try:
            mtime = datetime.fromtimestamp(f.stat().st_mtime)
            if mtime < cutoff and mtime < protect_cutoff:
                f.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed

@pyscript_executor  # noqa: F821
def _try_populate_cache_sync(text: str, voice: str, key: str, hint: str) -> bool:
    """Find TTS output in HA's cache (/config/tts/) and copy to our cache."""
    import hashlib as _hl
    from pathlib import Path as _P

    ha_hash = _hl.sha1(text.encode()).hexdigest()
    ha_tts_dir = _P("/config/tts")

    # HA filename: {sha1}_{lang}_{options_hash}_{engine}.{ext}
    matches = sorted(ha_tts_dir.glob(f"{ha_hash}_*"),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    if not matches:
        return False

    source = str(matches[0])
    # Estimate duration from file size (~10KB/sec for MP3)
    size = matches[0].stat().st_size
    duration = max(1.0, size / 10000)

    return _cache_save_sync(key, source, duration, hint)

async def _cache_key(text, voice):
    return _cache_key_sync(text, voice)
async def _cache_check(key):
    return _cache_check_sync(key)
async def _cache_save(key, source_path, duration, hint):
    return await asyncio.to_thread(_cache_save_sync, key, source_path, duration, hint)
async def _try_populate_cache(text, voice, key, hint):
    return _try_populate_cache_sync(text, voice, key, hint)
async def _cache_cleanup_daily():
    return _cache_cleanup_daily_sync()
async def _cache_cleanup_expired(max_age_days=30, static_max_age_days=90):
    return _cache_cleanup_expired_sync(max_age_days, static_max_age_days)
async def _cache_evict_by_size(max_size_mb=500, protect_age_hours=1.0):
    return _cache_evict_by_size_sync(max_size_mb, protect_age_hours)
async def _ha_tts_cleanup(max_age_days=30, protect_age_hours=1.0):
    return _ha_tts_cleanup_sync(max_age_days, protect_age_hours)


# ── Speaker Resolution ────────────────────────────────────────────────────────

def _get_default_speaker() -> str:
    """Return the configured default speaker, or first from config."""
    try:
        default = state.get("input_text.ai_default_speaker")  # noqa: F821
        if default and default not in ("unknown", "unavailable", ""):
            return _normalize_speaker(default)
    except Exception:
        pass
    if _speaker_cache and _speaker_cache["all_speakers"]:
        return _speaker_cache["all_speakers"][0]
    log.error(  # noqa: F821
        "tts_queue: no default speaker available — "
        "speaker cache empty and input_text.ai_default_speaker not set"
    )
    return "media_player.unknown"


def _zone_presence_entities() -> dict | None:
    """Zone → list of presence sensor entity IDs.

    Read on every call from entity_config.yaml fp2_zones, which
    state_bridge.py publishes on sensor.ai_zone_map. Zones that are not listed
    there have no sensor and are never treated as occupied. Returns None while
    sensor.ai_zone_map is not published yet (boot); the caller then uses the
    legacy binary_sensor.fp2_presence_sensor_<zone> naming, as before.
    """
    try:
        attrs = state.getattr("sensor.ai_zone_map")  # noqa: F821
    except Exception:
        return None
    if not attrs:
        return None
    fp2 = attrs.get("fp2_zones")
    if not isinstance(fp2, dict):
        return None
    zones = {}
    for entity_id, zone in fp2.items():
        if zone not in zones:
            zones[zone] = []
        zones[zone].append(entity_id)
    return zones


def _presence_fallback() -> tuple:
    """(degraded, no_presence_speaker), from binary_sensor.ai_presence_degraded.

    degraded: the sensor is on (N or more presence zones unavailable).
    no_presence_speaker: the house-wide no-presence speaker
    (input_text.ai_no_presence_speaker) as the ai_presence_fallback package
    resolves it: '' when it is not set, not available, or nobody is home.
    _resolve_speaker treats presence as down only when there is a speaker to
    use (the caller's or this one), so with none, presence routing is
    unchanged.
    """
    try:
        degraded = state.get("binary_sensor.ai_presence_degraded")  # noqa: F821
        attrs = state.getattr("binary_sensor.ai_presence_degraded") or {}  # noqa: F821
    except Exception:
        return False, ""
    speaker = str(attrs.get("no_presence_speaker") or "").strip()
    return degraded == "on", speaker


def _available_fallback(speaker) -> str:
    """A caller's fallback speaker, normalised; '' when unset or unavailable."""
    raw = str(speaker or "").strip()
    if raw.lower() in ("", "unknown", "unavailable", "none"):
        return ""
    s = _normalize_speaker(raw)
    try:
        if state.get(s) in ("unavailable", None):  # noqa: F821
            return ""
    except Exception:
        return ""
    return s


async def _resolve_speaker(
    target_mode: str, target: str | None, fallback_speaker: str = ""
) -> str | list[str]:
    try:
        await _ensure_speaker_cache()
        zone_speaker_map = _speaker_cache["zone_speaker_map"]
        zone_priority = _speaker_cache["zone_priority"]
        all_speakers = _speaker_cache["all_speakers"]

        if target_mode == "explicit":
            return _normalize_speaker(target) if target else _get_default_speaker()
        if target_mode == "source_room":
            return _normalize_speaker(target) if target else _get_default_speaker()
        if target_mode == "broadcast":
            return all_speakers

        # Presence routing. When presence is down (ai_presence_fallback package)
        # the zone scan is skipped and the no-presence speaker is used. Otherwise
        # zones are scanned in priority order; when no sensor sees anyone, the
        # no-presence speaker is used, else the default speaker as before.
        # A caller's own fallback_speaker (e.g. a blueprint instance's) comes
        # before the house-wide no-presence speaker in both cases, and is used
        # whether or not the house reads as occupied (on-demand requests).
        degraded, np_speaker = _presence_fallback()
        fb_speaker = _available_fallback(fallback_speaker)
        presence_down = degraded and (fb_speaker != "" or np_speaker != "")
        if not presence_down:
            zone_entities = _zone_presence_entities()
            for zone in zone_priority:
                if zone_entities is None:
                    sensors = [f"binary_sensor.fp2_presence_sensor_{zone}"]
                else:
                    sensors = zone_entities.get(zone, [])
                occupied = False
                for sensor in sensors:
                    try:
                        if state.get(sensor) == "on":  # noqa: F821
                            occupied = True
                            break
                    except Exception:
                        continue
                if not occupied:
                    continue
                speakers = zone_speaker_map.get(zone, [])
                for speaker in speakers:
                    try:
                        spk_state = state.get(speaker)  # noqa: F821
                        if spk_state not in ("unavailable", None):
                            return speaker
                    except Exception:
                        continue
                # All speakers in this zone unavailable — try next zone

        if fb_speaker:
            log.debug(  # noqa: F821
                f"tts_queue: caller fallback speaker {fb_speaker} "
                f"({'presence down' if presence_down else 'nobody detected'})"
            )
            return fb_speaker
        if np_speaker:
            log.debug(  # noqa: F821
                f"tts_queue: no-presence speaker {np_speaker} "
                f"({'presence down' if presence_down else 'nobody detected'})"
            )
            return np_speaker
        return _get_default_speaker()
    except Exception as exc:
        log.error(  # noqa: F821
            f"tts_queue: speaker resolution failed: {exc}"
        )
        return _get_default_speaker()


# ── Queue Management ──────────────────────────────────────────────────────────

@pyscript_compile  # noqa: F821
def _queue_add_sync(item: dict) -> int:
    with _queue_lock:
        _queue.append(item)
        _queue.sort(key=lambda x: (x["priority"], x["added_at"]))
        return len(_queue)

@pyscript_compile  # noqa: F821
def _queue_pop_sync() -> dict | None:
    with _queue_lock:
        return _queue.pop(0) if _queue else None

@pyscript_compile  # noqa: F821
def _queue_length_sync() -> int:
    with _queue_lock:
        return len(_queue)

@pyscript_compile  # noqa: F821
def _queue_count_by_priority_sync(priority: int) -> int:
    with _queue_lock:
        return sum(1 for item in _queue if item["priority"] == priority)


# ── Playback ──────────────────────────────────────────────────────────────────

async def _dispatch_speech(
    speaker: str, voice: str, message: str, options: dict | None,
    volume_level: float | None,
) -> None:
    """Send one spoken message to one speaker.

    On Sonos a volume goes with the announcement itself, so the music under it
    and the speaker's own volume stay as they are. tts.speak can't pass one on,
    so this makes the same play_media call that tts.speak makes internally.
    """
    if speaker in _sonos_players and volume_level is not None and volume_level > 0:
        from homeassistant.components.tts import generate_media_source_id

        media_id = generate_media_source_id(
            hass, message=message, engine=voice, language=None,  # noqa: F821
            options=options, cache=True,
        )
        await service.call(  # noqa: F821
            "media_player", "play_media",
            entity_id=speaker,
            media_content_id=media_id,
            media_content_type="music",
            announce=True,
            extra={"volume": _clip_volume(volume_level)},
        )
        return
    kwargs = dict(entity_id=voice, media_player_entity_id=speaker, message=message)
    if options:
        kwargs["options"] = options
    await service.call("tts", "speak", **kwargs)  # noqa: F821


def _clip_volume(volume_level: float) -> int:
    """Convert 0.0-1.0 to the 1-100 that Sonos announcements take."""
    return max(1, min(100, int(round(float(volume_level) * 100))))


async def _play_tts(
    speaker: str | list[str],
    text: str,
    voice: str,
    volume_level: float | None = None,
    voice_id: str = "",
) -> None:
    """Play TTS via tts.speak. Announce/ducking is automatic on supported speakers."""
    # Guard: reject text that's only whitespace, emojis, or speaker tags —
    # ElevenLabs strips these and returns 400 "input_text_empty".
    stripped = re.sub(r'[\s\U00010000-\U0010ffff\u200d\u2600-\u27bf\ufe0f]', '', text or '')
    if not stripped:
        log.warning(f"tts_queue: skipping empty-after-strip text: {text!r}")  # noqa: F821
        return
    # ── Transparent remap: old per-character entities → HACS custom TTS ──
    remap = _TTS_ENTITY_REMAP.get(voice)
    if remap:
        voice = remap[0]       # tts.elevenlabs_custom_tts
        voice_id = remap[1]    # profile name (e.g., "Quark - Kwork v0.6")
    elif voice == "tts.elevenlabs_custom_tts" and voice_id:
        # Already targeting HACS entity — resolve UUID → profile name if needed
        profile = _VOICE_UUID_TO_PROFILE.get(voice_id)
        if profile:
            voice_id = profile
    targets = speaker if isinstance(speaker, list) else [speaker]
    if volume_level is not None and volume_level > 0:
        for s in targets:
            if s in _sonos_players:
                continue  # _dispatch_speech sends the volume with the announcement
            try:
                await service.call("media_player", "volume_set",  # noqa: F821
                                   entity_id=s, volume_level=volume_level)
            except Exception:
                pass
    # ── Voice mood modulation (v3): stability + tag prefix ──
    _mood_opts = {}
    _mood_tags = ""
    if state.get("input_boolean.ai_voice_mood_enabled") == "on":  # noqa: F821
        _agent = _voice_to_agent(voice, voice_id=voice_id)
        if _agent and _agent != "unknown":
            # Stability — the one VoiceSettings param v3 respects
            try:
                _sv = state.get(f"input_number.ai_voice_mood_{_agent}_stability")  # noqa: F821
            except NameError:
                _sv = None
            if _sv not in (None, "unknown", "unavailable"):
                _mood_opts["stability"] = float(_sv)
            # Tag prefix for non-tagged text
            try:
                _tv = state.get(f"sensor.ai_voice_mood_{_agent}_tags")  # noqa: F821
            except NameError:
                _tv = None
            if _tv not in (None, "unknown", "unavailable", ""):
                _mood_tags = _tv.strip()
    # Inject mood tags for non-tagged messages (notifications, announcements).
    # Messages from agents already contain tags — "[" check avoids double-tagging.
    if _mood_tags and "[" not in text:
        text = f"{_mood_tags} {text}"

    for s in targets:
        try:
            opts = {"voice": voice_id} if voice_id else {}
            opts.update(_mood_opts)  # mood modulation values
            log.info(  # noqa: F821
                f"tts_queue: _play_tts calling tts.speak on {s} "
                f"voice={voice} voice_id={voice_id} text_len={len(text or '')}"
            )
            await _dispatch_speech(s, voice, text, opts or None, volume_level)
            log.info(f"tts_queue: _play_tts tts.speak dispatched for {s}")  # noqa: F821
        except Exception as e:
            # ── T24-1a: ElevenLabs outage fallback → HA Cloud ──
            if _is_elevenlabs_voice(voice):
                fallback_voice = _get_fallback_tts_voice()
                log.warning(  # noqa: F821
                    f"tts_queue: ElevenLabs failed for {s} ({e}), "
                    f"retrying with {fallback_voice}"
                )
                try:
                    # Strip stage directions for HA Cloud (can't process them)
                    fallback_text = re.sub(r'\[.*?\]', '', text).strip() or text
                    await _dispatch_speech(s, fallback_voice, fallback_text, None, volume_level)
                except Exception as e2:
                    log.error(f"tts_queue: HA Cloud fallback also failed for {s}: {e2}")  # noqa: F821
            else:
                log.error(f"tts_queue: tts.speak failed for {s}: {e}")  # noqa: F821

async def _play_media(
    speaker: str | list[str],
    media_path: str,
    volume_level: float | None = None,
    announce: bool = False,
) -> None:
    """Play a media file via media_player.play_media."""
    targets = speaker if isinstance(speaker, list) else [speaker]
    own_volume = announce and volume_level is not None and volume_level > 0
    if volume_level is not None and volume_level > 0:
        for s in targets:
            if own_volume and s in _sonos_players:
                continue  # sent with the announcement below
            try:
                await service.call("media_player", "volume_set",  # noqa: F821
                                   entity_id=s, volume_level=volume_level)
            except Exception:
                pass
    for s in targets:
        try:
            kwargs = {
                "entity_id": s,
                "media_content_id": media_path,
                "media_content_type": "music",
            }
            if announce:
                kwargs["announce"] = True
                if own_volume and s in _sonos_players:
                    kwargs["extra"] = {"volume": _clip_volume(volume_level)}
            await service.call("media_player", "play_media", **kwargs)  # noqa: F821
        except Exception as e:
            log.error(f"tts_queue: play_media failed for {s}: {e}")  # noqa: F821

async def _stop_playback(speaker: str | list[str]) -> None:
    targets = speaker if isinstance(speaker, list) else [speaker]
    for s in targets:
        try:
            await service.call("media_player", "media_stop", entity_id=s)  # noqa: F821
        except Exception as exc:
            log.warning("tts_queue: media_stop failed for %s: %s", s, exc)  # noqa: F821

def _is_speaker_playing(entity_id: str) -> bool:
    """Check if a media_player entity is currently playing."""
    try:
        return state.get(entity_id) == "playing"  # noqa: F821
    except Exception:
        return False


def _playing_for(entity_id: str) -> float:
    """Return how many seconds the player has been in its current state (0 if unknown)."""
    try:
        changed = state.get(f"{entity_id}.last_changed")  # noqa: F821
        return (datetime.now(timezone.utc) - changed).total_seconds()
    except Exception:
        return 0.0


def _speech_is_playing(speaker: str, mixes_in: bool) -> bool:
    """Is somebody talking on this speaker, as opposed to music playing?

    mixes_in: the new item will be an announcement on top of what plays. When
    it won't, it would replace the music, so anything playing counts.
    """
    if not _is_speaker_playing(speaker):
        return False
    if not mixes_in:
        return True
    if speaker not in _satellite_players:
        return False
    return _playing_for(speaker) < SPEECH_MAX_SECONDS


def _get_playback_timeout() -> float:
    """Return playback timeout from helper (default 30s)."""
    return _get_max_timeout()


def _any_playing(targets) -> bool:
    for t in targets:
        if _is_speaker_playing(t):
            return True
    return False


async def _wait_for_playback_done(speaker, est_secs: float, gen_buf: float) -> None:
    """Wait until speech the queue started has ended, then the post buffer.

    For items without announce mode. Two phases: the speaker must START playing
    (up to the generation buffer + 5 s: ElevenLabs takes about 1 s for its first
    audio), then STOP (debounced). It used to look for 'playing' for only 0.3 s
    after dispatch and then took the item for finished.

    A speaker that never reports 'playing' while it speaks (Echo: not once in
    3 days of history, 2026-12-20) gets the text-length estimate instead,
    which runs long, never short. Bounded by the estimate + the playback
    timeout, so a speaker that stays 'playing' can't wedge the queue.
    """
    loop = asyncio.get_event_loop()
    t0 = loop.time()
    targets = speaker if isinstance(speaker, list) else [speaker]
    # Phase 1: playback must start
    start_deadline = t0 + min(est_secs, gen_buf + 5.0)
    started = False
    while loop.time() < start_deadline:
        if _preempted:
            return
        if _any_playing(targets):
            started = True
            break
        await asyncio.sleep(0.1)
    if not started:
        log.info(  # noqa: F821
            f"tts_queue: no playback seen on {speaker} — estimate "
            f"{est_secs:.1f}s instead"
        )
        while loop.time() < t0 + est_secs:
            if _preempted:
                return
            await asyncio.sleep(0.25)
        return
    # Phase 2: wait for it to stop
    hard_deadline = t0 + est_secs + _get_playback_timeout()
    timed_out = True
    while loop.time() < hard_deadline:
        if _preempted:
            return
        if not _any_playing(targets):
            # Debounce: a brief blip back to 'playing' keeps waiting
            await asyncio.sleep(PLAYBACK_SETTLE_DELAY)
            if not _any_playing(targets):
                timed_out = False
                break
            continue
        await asyncio.sleep(_get_poll_interval())
    if timed_out:
        log.warning(  # noqa: F821
            f"tts_queue: playback timeout ({est_secs + _get_playback_timeout():.0f}s) "
            f"waiting for {speaker}"
        )
    # Post-buffer: hardware audio lag after entity goes idle
    if not _preempted:
        await asyncio.sleep(_get_post_buffer())


async def _end_duck_session(session_id: str) -> None:
    """End a duck_manager session now. The caller has already waited for the audio."""
    try:
        await hass.services.async_call(  # noqa: F821
            "pyscript", "duck_manager_restore",
            {"session_id": session_id, "wait_for_playback": False},
            blocking=True, return_response=True,
        )
    except Exception as exc:
        log.warning(f"tts_queue: duck_manager_restore failed: {exc}")  # noqa: F821


def _increment_counter(entity_id: str) -> None:
    global _budget_save_counter
    try:
        current = float(state.get(entity_id) or 0)  # noqa: F821
        state.set(entity_id, current + 1,  # noqa: F821
                  new_attributes=dict(state.getattr(entity_id) or {}))  # noqa: F821
    except Exception:
        pass
    # I-33: Trigger budget save every 10 TTS calls
    _budget_save_counter += 1
    if _budget_save_counter >= 10:
        _budget_save_counter = 0
        try:
            task.create(_budget_save_to_l2())  # noqa: F821
        except Exception:
            pass

def _increment_counter_by(entity_id: str, amount: int) -> None:
    """Increment a counter by a specific amount (I-33: TTS char counting)."""
    try:
        current = float(state.get(entity_id) or 0)  # noqa: F821
        state.set(entity_id, min(current + amount, 999999),  # noqa: F821
                  new_attributes=dict(state.getattr(entity_id) or {}))  # noqa: F821
    except Exception:
        pass


# ── Preemption ────────────────────────────────────────────────────────────────

async def _maybe_preempt(new_priority: int) -> bool:
    global _preempted
    if _current_item is None:
        return False
    if new_priority < _current_item["priority"]:
        speaker = _current_item.get("resolved_speaker")
        if speaker:
            await _stop_playback(speaker)
        _preempted = True
        return True
    return False


# ── Queue Processor ───────────────────────────────────────────────────────────



async def _wait_announce_edge(speaker, est_secs: float, gen_buf: float):
    """End an announce-native item on the speaker's playing -> idle edge.

    Only for _satellite_players: ESPHome players and their Music Assistant
    twins, which mirror the same edges. Measured 2026-12-05 on the workshop
    ESP: the playing -> idle edge matched the real end of the audio
    every time, while the text-length estimate overshot by 4-8s (est/actual
    16.2/9.6, 18.8/10.7, 17.1/13.2) and held the handoff mic ~7s too long.

    Returns (done, seconds_spent). done=False means the caller falls back to
    the estimate: not a satellite player, or the start of playback was never
    seen (clip too short to catch, dispatch failed). The caller must not call
    this when the speaker was already playing before the item (music
    underneath never leaves 'playing').
    """
    loop = asyncio.get_event_loop()
    t0 = loop.time()
    if not isinstance(speaker, str) or speaker not in _satellite_players:
        return False, 0.0
    # Phase 1: playback must START after dispatch (TTS generation + lead-in)
    start_deadline = t0 + min(est_secs, gen_buf + 5.0)
    started = False
    while loop.time() < start_deadline:
        if _preempted:
            return True, loop.time() - t0
        if _is_speaker_playing(speaker):
            started = True
            break
        await asyncio.sleep(0.1)
    if not started:
        return False, loop.time() - t0
    # Phase 2: wait for it to stop. Same worst case as before (estimate + cap).
    hard_deadline = t0 + est_secs + _get_playback_timeout()
    while loop.time() < hard_deadline:
        if _preempted:
            break
        if not _is_speaker_playing(speaker):
            # Debounce: a brief blip back to 'playing' keeps waiting
            await asyncio.sleep(PLAYBACK_SETTLE_DELAY)
            if not _is_speaker_playing(speaker):
                break
            continue
        await asyncio.sleep(0.25)
    return True, loop.time() - t0


def _is_holding(priority) -> bool:
    """True while messages of this priority wait for a phone call to end."""
    try:
        return (
            priority > PRIORITY_EMERGENCY
            and state.get("sensor.ai_phone_call_active") == "on"  # noqa: F821
            and state.get("input_boolean.ai_phone_call_defer_tts") == "on"  # noqa: F821
        )
    except NameError:
        return False


def _parse_max_age(value):
    """Minutes given by the caller. None = house-wide ("", "house" or not a number)."""
    try:
        minutes = float(value)
    except (TypeError, ValueError):
        return None
    return minutes if minutes >= 0 else None


def _too_old(item) -> bool:
    """Is it too late to say this? Only a message that had to wait gets here old."""
    minutes = item.get("max_age_minutes")
    if minutes is None:
        # House-wide. Alerts always get said, unless the caller limits them.
        if item.get("priority", PRIORITY_LOW) <= PRIORITY_ALERT:
            return False
        try:
            minutes = float(state.get("input_number.ai_tts_max_age_minutes"))  # noqa: F821
        except (NameError, TypeError, ValueError):
            minutes = DEFAULT_MAX_AGE_MINUTES
    return minutes > 0 and time.time() - item.get("added_at", time.time()) > minutes * 60


async def _process_queue() -> None:
    global _processing, _current_item, _preempted, _pre_queue_playing, _last_item_completed_at
    _set_result("processing", op="queue_drain")
    try:
        while True:
            item = _queue_pop_sync()
            if item is None:
                break
            with _queue_lock:
                _current_item = item
                _preempted = False

            # Snapshot speaker state before playback — used by the
            # was-playing fallback in the completion detection below.
            # _play_item() takes it again after its conflict wait.
            _pre_speaker = item.get("resolved_speaker")
            if _pre_speaker and isinstance(_pre_speaker, str):
                item["_was_playing_before"] = _is_speaker_playing(_pre_speaker)

            try:
                # A reason comes back when nothing was played: held, too old,
                # speaker busy. Then there is no audio to wait for.
                not_played = await _play_item(item)
                with _queue_lock:
                    was_preempted = _preempted
                if not not_played and not was_preempted and not item.get("test_mode"):
                    speaker = item.get("resolved_speaker")
                    if speaker:
                        # Announce-capable speakers (Sonos/ESP) don't change
                        # entity state reliably during announce — use a
                        # text-length estimate instead of state polling.
                        if item.get("announce_native"):
                            text_len = len(item.get("text") or "")
                            gen_buf = _get_generation_buffer()
                            est_secs = max(2.0, text_len / 11.0) + gen_buf
                            # ESPHome players: end on the real playback edge
                            # (see _wait_announce_edge). Everything else, and
                            # any ESP item whose start was not seen, keeps the
                            # estimate + tail-extend below.
                            _edge_done, _edge_spent = (False, 0.0)
                            if not item.get("_was_playing_before"):
                                _edge_done, _edge_spent = await _wait_announce_edge(
                                    speaker, est_secs, gen_buf
                                )
                            if _edge_done:
                                log.info(  # noqa: F821
                                    f"tts_queue: announce-native ended on playback "
                                    f"edge after {_edge_spent:.1f}s (estimate "
                                    f"{est_secs:.1f}s) on {speaker}"
                                )
                            else:
                                log.info(  # noqa: F821
                                    f"tts_queue: announce-native wait "
                                    f"{est_secs:.1f}s for {text_len} chars "
                                    f"(gen_buf={gen_buf:.1f})"
                                )
                                await asyncio.sleep(max(0.0, est_secs - _edge_spent))
                            # The estimate alone is not enough. Measured against
                            # real playback on the workshop ESP it misses in both
                            # directions (est/actual: 19.5/19.1, 16.2/9.6,
                            # 18.8/10.7, 17.1/13.2 -- and 24.7/26.1). Over-waiting
                            # is harmless; UNDER-waiting cuts the tail off, and
                            # everything downstream keys off this queue going idle.
                            # A 249-char Spanish line ran 26.1s against a 24.7s
                            # estimate, so the handoff farewell lost its last ~1.7s
                            # and the greeting that followed was cut short.
                            #
                            # The comment above says announce-capable speakers do
                            # not report state during announce. That is not true of
                            # this ESP: when it is the target it reports
                            # playing -> idle, and in the clean case agreed with the
                            # estimate to 0.2s. So use state to EXTEND the wait
                            # only, never to shorten it -- if the estimate was
                            # already generous nothing changes, and if it was short
                            # we now hold until the audio really ends. Bounded, so
                            # a speaker that never leaves 'playing' (music resuming
                            # underneath) cannot wedge the queue.
                            #
                            # Only while it can be speech. With music underneath
                            # this held every announcement the full 30s, at the
                            # announcement's volume (2026-12-20).
                            _tail_deadline = (
                                asyncio.get_event_loop().time()
                                + _get_playback_timeout()
                            )
                            _tail_waited = 0.0
                            while (
                                not item.get("_was_playing_before")
                                and asyncio.get_event_loop().time() < _tail_deadline
                            ):
                                if _preempted or not _speech_is_playing(speaker, True):
                                    break
                                await asyncio.sleep(0.25)
                                _tail_waited += 0.25
                            if _tail_waited:
                                log.info(  # noqa: F821
                                    f"tts_queue: estimate was short — held "
                                    f"{_tail_waited:.1f}s more for {speaker}"
                                )
                        else:
                            # If speaker was already playing (e.g. radio/music),
                            # state polling won't work — it never leaves 'playing'.
                            # Fall back to text-length time estimate.
                            if item.get("_was_playing_before"):
                                text_len = len(item.get("text") or "")
                                gen_buf = _get_generation_buffer()
                                est_secs = max(2.0, text_len / 11.0) + gen_buf
                                log.info(  # noqa: F821
                                    f"tts_queue: was-playing fallback wait "
                                    f"{est_secs:.1f}s for {text_len} chars "
                                    f"on {speaker} (gen_buf={gen_buf:.1f})"
                                )
                                await asyncio.sleep(est_secs)
                            else:
                                text_len = len(item.get("text") or "")
                                gen_buf = _get_generation_buffer()
                                await _wait_for_playback_done(
                                    speaker, max(2.0, text_len / 11.0) + gen_buf, gen_buf
                                )
                    else:
                        await asyncio.sleep(_get_playback_buffer())

                # ── Fire completion event for downstream coordination ──
                # Re-read preemption flag (may have changed during wait)
                if not_played:
                    # A held item fires again, with completed=True, when it
                    # really plays after the call.
                    _fire_not_queued(item.get("metadata"), item.get("priority", 3), not_played)
                else:
                    _last_item_completed_at = time.monotonic()
                if not not_played and not item.get("test_mode"):
                    with _queue_lock:
                        _final_preempted = _preempted
                    _meta = dict(item.get("metadata") or {})
                    # Strip reserved keys to prevent overwrites
                    for _rk in ("completed", "priority", "speaker"):
                        _meta.pop(_rk, None)
                    event.fire(  # noqa: F821
                        "tts_queue_item_completed",
                        completed=not _final_preempted,
                        priority=item.get("priority", 3),
                        speaker=str(item.get("resolved_speaker") or ""),
                        **_meta,
                    )
            except Exception as e:
                log.error(f"tts_queue playback error: {e}")  # noqa: F821
            finally:
                # ── Restore speaker volume, now that the audio has ended ──
                # _play_item() defers this for announce-native items because it
                # only DISPATCHES the audio; the wait above is what tracks the
                # real duration. Doing it here means the tail plays at the
                # volume it was announced at, instead of dropping back to the
                # background level partway through.
                #
                # In `finally`, not in the happy path: the except above swallows
                # a playback error and carries on to the next item, so on that
                # branch the speaker would keep the TTS volume permanently.
                # Preemption is fine too — the audio was cut short, so restoring
                # immediately is the correct behaviour.
                # Other players first: lowered until the speech above has ended.
                _duck_session = item.pop("_pending_duck_session", None)
                if _duck_session:
                    await _end_duck_session(_duck_session)
                _pending_restore = item.pop("_pending_volume_restore", None)
                if _pending_restore:
                    _settle = _pending_restore[2] if len(_pending_restore) > 2 else 0
                    try:
                        _settle = max(0.0, min(float(_settle), 30.0))
                    except (TypeError, ValueError):
                        _settle = 0.0
                    if _settle:
                        await asyncio.sleep(_settle)
                    await _restore_speaker_volume(
                        _pending_restore[0], _pending_restore[1]
                    )
    finally:
        # Resume announce-native speakers that were playing before the
        # queue started but got stopped by preemption (media_stop).
        for spk in list(_pre_queue_playing):
            try:
                spk_state = state.get(spk)  # noqa: F821
                if spk_state in ("paused", "idle"):
                    await service.call("media_player", "media_play",  # noqa: F821
                                       entity_id=spk)
                    log.info(  # noqa: F821
                        f"tts_queue: resumed {spk} after queue drain "
                        f"(was playing before TTS)"
                    )
            except Exception as exc:
                log.warning(f"tts_queue: resume {spk} failed: {exc}")  # noqa: F821
        _pre_queue_playing = {}

        with _queue_lock:
            _current_item = None
            _processing = False
        _set_result("idle", op="queue_idle", queue_length=0)

async def _restore_speaker_volume(speaker_single, original_volume) -> None:
    """Put a speaker back to the volume it held before TTS, and re-sync the guard.

    Extracted so it can be called from two places: immediately, when a duck
    session has already waited out playback, and deferred to _process_queue()
    when it has not. Timing is the caller's problem; this only does the restore.
    """
    try:
        await service.call("media_player", "volume_set",  # noqa: F821
                           entity_id=speaker_single, volume_level=original_volume)
    except Exception as exc:
        log.warning(f"tts_queue: volume restore failed for {speaker_single}: {exc}")  # noqa: F821
    # Duck guard snapshot sync
    try:
        if state.get("input_boolean.ai_duck_guard_enabled") == "on":  # noqa: F821
            await hass.services.async_call(  # noqa: F821
                "pyscript", "duck_manager_update_snapshot",
                # Read from the speaker before speaking: during a conversation
                # that's the raised volume, not the one to go back to.
                {"entity_id": speaker_single, "volume_level": original_volume,
                 "detected": True},
                blocking=True, return_response=True,
            )
    except Exception:
        pass


async def _play_item(item: dict):
    """Play a single queue item via tts.speak or media_player.play_media.

    Returns None when it was dispatched, or the reason why nothing was played:
    "too_old", "held", "speaker_busy" or "nothing_to_say".
    """
    text = item.get("text")
    voice = item.get("voice")
    # Strip LLM stage directions like [thoughtful pause], [sigh], [pause]
    # Preserve for ElevenLabs eleven_v3 (processes [tags] as performative cues)
    if text:
        try:
            strip_dirs = state.get("input_boolean.ai_tts_strip_stage_directions") != "off"
        except Exception:
            strip_dirs = True
        if strip_dirs and not _is_elevenlabs_voice(voice):
            text = re.sub(r'\[.*?\]', '', text).strip() or None
    # Strip leaked tool/function narration from LLM responses
    if text:
        text = _sanitize_tool_narration(text)
    speaker = item.get("resolved_speaker")
    volume_level = item.get("volume_level")
    announce = item.get("announce", True)
    media_file = item.get("media_file")
    voice_id = item.get("voice_id", "")
    test_mode = item.get("test_mode", False)
    cache_hint = item.get("cache", "none")

    # ── Too late to say it? ("coffee is ready", 16 minutes after the call began) ──
    if _too_old(item):
        log.info(  # noqa: F821
            f"tts_queue: dropped, too old after {(time.time() - item['added_at']) / 60:.0f} min "
            f"(priority={item['priority']}, speaker={speaker})"
        )
        return "too_old"

    # ── I-30: Defer during phone calls (P0 emergency always plays) ──
    if _is_holding(item.get("priority", 3)):
        with _queue_lock:
            _deferred_queue.append(item)
        log.debug(  # noqa: F821
            f"tts_queue: deferred during phone call "
            f"(priority={item['priority']}, deferred={len(_deferred_queue)})"
        )
        return "held"

    # Will this be an announcement on top of what plays? tts.speak always
    # announces; a file or a cached clip only does when the caller asks for it.
    mixes_in = bool(
        item.get("can_announce")
        and not media_file
        and (announce or cache_hint == "none")
    )

    # ── I-38: Conflict mode check (skip/wait/override) ──
    if speaker and not isinstance(speaker, list):
        try:
            conflict_mode = state.get("input_select.ai_tts_conflict_mode") or "override"  # noqa: F821
            if conflict_mode == "skip" and state.get(speaker) == "playing":  # noqa: F821
                log.debug(f"tts_queue: skipped — {speaker} already playing (conflict=skip)")  # noqa: F821
                return "speaker_busy"
            elif conflict_mode == "wait" and _speech_is_playing(speaker, mixes_in):
                # Actually wait, rather than pausing 1.5s and dispatching anyway.
                # The old flat sleep made "wait" behave identically to
                # "override" for anything longer than 1.5s — which is
                # everything: measured tts_queue busy spans run to a 21.5s
                # median. The second item landed on top of the first, mixing on
                # announce-capable speakers and cutting it off mid-word on the
                # rest, so a user who deliberately chose "wait" got "override"
                # with no indication. Bounded by the same helper the playback
                # loop uses, so a stuck speaker cannot wedge the queue.
                #
                # Only for speech: music doesn't end, so waiting for it held
                # every announcement the full 30s for nothing (2026-12-20).
                _conflict_deadline = (
                    asyncio.get_event_loop().time() + _get_playback_timeout()
                )
                while asyncio.get_event_loop().time() < _conflict_deadline:
                    if _preempted or not _speech_is_playing(speaker, mixes_in):
                        break
                    await asyncio.sleep(0.25)
                else:
                    log.warning(  # noqa: F821
                        f"tts_queue: {speaker} still playing after "
                        f"{_get_playback_timeout():.0f}s (conflict=wait) — "
                        f"dispatching anyway"
                    )
                log.debug(f"tts_queue: proceeding — {speaker} free (conflict=wait)")  # noqa: F821
        except Exception:
            pass

    # ── What plays underneath? Read after the conflict wait and before ducking ──
    # Read earlier, the end of somebody's reply counted as "was playing": the
    # item then ended on the estimate instead of the playback edge, and the
    # satellite got a media_play for music that never was (both handoffs on
    # 2026-12-11 and 12-12).
    if speaker and isinstance(speaker, str):
        item["_was_playing_before"] = _is_speaker_playing(speaker)
        # Remember music on announce-native speakers, to resume it after the
        # queue drains if preemption stopped it (media_stop kills both the TTS
        # and the stream underneath on Sonos).
        if (
            item.get("announce_native")
            and item["_was_playing_before"]
            and not _speech_is_playing(speaker, True)
        ):
            _pre_queue_playing[speaker] = True

    # ── I-46: ElevenLabs credit gate + budget fallback + test session TTS swap ──
    if voice and _is_elevenlabs_voice(voice):
        try:
            tts_test = state.get("input_boolean.ai_tts_test_mode") == "on"  # noqa: F821
            fallback_on = state.get("input_boolean.ai_budget_fallback_active") == "on"  # noqa: F821
            credits_low = False
            if not tts_test and not fallback_on:
                credits = int(float(
                    state.get("sensor.elevenlabs_credits_remaining") or "999999"  # noqa: F821
                ))
                floor = int(float(
                    state.get("input_number.ai_elevenlabs_credit_floor") or "5000"  # noqa: F821
                ))
                credits_low = credits <= floor
            if tts_test or fallback_on or credits_low:
                original_voice = voice
                voice = _get_fallback_tts_voice()
                item["voice"] = voice
                item["voice_id"] = ""
                voice_id = ""
                reason = "test_session" if tts_test else ("fallback" if fallback_on else "credits_low")
                log.info(  # noqa: F821
                    f"tts_queue: TTS swap {original_voice} → {voice} ({reason})"
                )
                # Strip ElevenLabs stage direction tags — HA Cloud speaks them literally
                if text:
                    text = re.sub(r'\[.*?\]', '', text).strip() or text
        except Exception:
            pass  # fail-open: play with original voice

    _increment_counter("sensor.ai_tts_calls_today")

    # I-33: Count TTS characters (ElevenLabs billing unit)
    if text:
        _increment_counter_by("sensor.ai_tts_chars_today", len(text))

    # I-33 Phase 2: Per-agent TTS tracking
    try:
        tts_agent = _voice_to_agent(voice, voice_id=voice_id, agent=item.get("agent", ""))
        await service.call(  # noqa: F821
            "pyscript", "budget_track_call",
            service_type="tts",
            agent=tts_agent,
            calls=1,
            chars=len(text) if text else 0,
        )
    except Exception:
        pass

    if test_mode:
        log.info(  # noqa: F821
            f"tts_queue [TEST] priority={item['priority']} "
            f"speaker={speaker} text={text!r} voice={voice}"
        )
        return

    # ── Volume save (for restore_volume callers) ──
    original_volume = None
    restore_vol = item.get("restore_volume", False)
    restore_delay_sec = item.get("volume_restore_delay", 8)
    speaker_single = speaker if isinstance(speaker, str) else (speaker[0] if speaker else None)
    # A Sonos announcement carries its own volume: nothing to save or put back.
    # A file or a cached clip that isn't announced still sets the speaker's.
    own_volume = speaker_single in _sonos_players and not media_file and (
        announce or (cache_hint == "none" and not item.get("chime_path"))
    )

    if restore_vol and volume_level and float(volume_level) > 0 and speaker_single and not own_volume:
        try:
            original_volume = float(state.get(speaker_single + ".volume_level") or 0)  # noqa: F821
            if original_volume <= 0:
                original_volume = None  # no valid volume to restore
        except Exception as exc:
            log.warning(f"tts_queue: volume save failed for {speaker_single}: {exc}")  # noqa: F821

    # ── Duck background media via duck_manager ──
    # Skip ducking entirely for announce-native speakers — they handle
    # ducking locally via announce mode, no need to duck other rooms.
    session_id = None
    dispatched = False  # audio started: then _process_queue() ends the duck session
    if item.get("duck", True) and not item.get("announce_native"):
        try:
            speaker_detail = speaker if isinstance(speaker, str) else speaker[0]
            result = await hass.services.async_call(  # noqa: F821
                "pyscript", "duck_manager_duck",
                {"source": "tts_queue", "detail": speaker_detail},
                blocking=True, return_response=True,
            )
            if result:
                session_id = result.get("session_id", "")
        except Exception as exc:
            log.warning(f"tts_queue: duck_manager_duck failed: {exc}")  # noqa: F821

    try:
        # ── I-10: Pre-speech chime/jingle (activated from "reserved") ──
        chime = item.get("chime_path")
        if chime:
            await _play_media(speaker=speaker, media_path=chime,
                              volume_level=volume_level, announce=announce)
            dispatched = True
            chime_dur = item.get("chime_duration_ms", 0)
            if chime_dur > 0:
                post_buf = _get_post_buffer()
                wait_s = (chime_dur / 1000.0) + post_buf
                log.debug("tts_queue: chime wait %.2fs (duration=%dms + buffer=%.1fs)",  # noqa: F821
                          wait_s, chime_dur, post_buf)
                await asyncio.sleep(wait_s)
            else:
                await asyncio.sleep(_get_post_buffer())

        if media_file:
            await _play_media(speaker=speaker, media_path=media_file,
                              volume_level=volume_level)
            dispatched = True
            return

        if text and voice:
            # ── Cache HIT path ──
            if cache_hint != "none":
                key = await _cache_key(text, voice)
                hit = await _cache_check(key)
                if hit:
                    _increment_counter("sensor.ai_tts_cache_hits_today")
                    await _play_media(
                        speaker=speaker,
                        media_path=f"/local/tts_cache/{key}.mp3",
                        volume_level=volume_level,
                        announce=announce,
                    )
                    dispatched = True
                    return

            # ── Cache MISS / uncacheable path ──
            await _play_tts(speaker=speaker, text=text, voice=voice,
                            volume_level=volume_level, voice_id=voice_id)
            dispatched = True

            # Opportunistic cache save (non-blocking, fail-silent)
            if cache_hint != "none":
                try:
                    saved = await _try_populate_cache(text, voice, key, cache_hint)
                    if saved:
                        log.debug(f"tts_queue: cached {key} (hint={cache_hint})")  # noqa: F821
                except Exception:
                    pass

            return

        log.warning("tts_queue: _play_item called with no text/voice and no media_file")  # noqa: F821
        return "nothing_to_say"
    finally:
        # ── Background media: lowered until the speech has ended ──
        # This function only STARTS the audio. Ending the session here left
        # duck_manager to guess the end: it looked 0.1 s before the speaker
        # reported 'playing', took the speech for finished, and turned
        # everything back up 5.3 s later, in the middle of longer answers
        # (2026-12-20, Kodi back 2.5 s before the end). Once audio was
        # started, _process_queue() ends the session after its own wait for
        # the end of the speech. Nothing started: end it now.
        if session_id:
            if dispatched:
                item["_pending_duck_session"] = session_id
            else:
                await _end_duck_session(session_id)

        # ── Restore original TTS speaker volume ──
        # With a duck session, after the other players, without a settle
        # buffer, as it always was.
        #
        # WITHOUT one (announce-native), this used to `await
        # asyncio.sleep(restore_delay_sec)` — a flat 8s — and restore here. But
        # _play_item() only DISPATCHES the audio; the caller, _process_queue(),
        # waits out the real duration afterwards (tts_queue.py:1160-1191). So
        # the restore landed 8s after the announcement STARTED, not after it
        # finished, and every announcement longer than that played its tail at
        # the pre-TTS (background) volume. Measured tts_queue busy spans:
        # median 21.5s, p90 41.0s — so the quiet tail was the normal case, not
        # an edge case. Silent, too: a bare sleep reports nothing.
        #
        # Hand it to _process_queue() to run once the audio has actually ended.
        # `volume_restore_delay` keeps its name but changes reference point: it
        # used to be measured from DISPATCH and had to be long enough to cover
        # the whole utterance; it is now a settle buffer applied AFTER playback
        # ends. Anyone who raised it to stop their announcements going quiet can
        # now lower it. It is carried through rather than dropped so the input
        # does not become a setting that silently does nothing.
        if original_volume is not None:
            if session_id and not dispatched:
                await _restore_speaker_volume(speaker_single, original_volume)
            elif session_id:
                item["_pending_volume_restore"] = (speaker_single, original_volume, 0)
            else:
                item["_pending_volume_restore"] = (
                    speaker_single, original_volume, restore_delay_sec
                )


# ── Event Trigger ─────────────────────────────────────────────────────────────

@event_trigger("tts_queue_item_added")  # noqa: F821
async def _on_queue_item_added(**kwargs):
    global _processing, _processing_started_at
    with _queue_lock:
        if _processing:
            return
        _processing = True
        _processing_started_at = time.monotonic()
    try:
        await _process_queue()
    except Exception as exc:
        log.error(f"tts_queue: queue processor crashed: {exc}")  # noqa: F821
        with _queue_lock:
            _processing = False
        _set_result("idle", op="queue_idle", queue_length=0)


# ── Test Mode ────────────────────────────────────────────────────────────────

def _is_test_mode() -> bool:
    try:
        return str(
            state.get("input_boolean.ai_test_mode") or "off"  # noqa: F821
        ).lower() == "on"
    except NameError:
        return False


# ── I-30: Deferred Queue Flush ────────────────────────────────────────────────

@event_trigger("tts_queue_flush_deferred")  # noqa: F821
async def _on_flush_deferred(**kwargs):
    """Move deferred items back to main queue after phone call ends."""
    await tts_queue_flush_deferred()


@service(supports_response="optional")  # noqa: F821
async def tts_queue_flush_deferred():
    """
    yaml
    name: TTS Queue Flush Deferred
    description: >-
      Move items deferred during phone calls back to the main queue
      and trigger processing. Items that are too old by now are dropped.
    """
    if _is_test_mode():
        log.info("tts_queue [TEST]: would flush deferred queue")  # noqa: F821
        return

    with _queue_lock:
        count = len(_deferred_queue)
        if count == 0:
            return {"status": "ok", "op": "flush_deferred", "flushed": 0}
        _queue.extend(_deferred_queue)
        _deferred_queue.clear()
        _queue.sort(key=lambda x: (x["priority"], x["added_at"]))

    log.info(f"tts_queue: flushed {count} deferred items back to queue")  # noqa: F821
    event.fire("tts_queue_item_added")  # noqa: F821
    _set_result("queued", op="flush_deferred", flushed=count,
                queue_length=_queue_length_sync())
    return {"status": "ok", "op": "flush_deferred", "flushed": count}


# ── Service ───────────────────────────────────────────────────────────────────

# ── Blueprint / Automation Callable Pattern (Follow-Me) ──────────────────────
#
# All TTS playback should route through tts_queue_speak. Two primary modes:
#
#   1. Follow-Me (default): target_mode="presence"
#      The queue scans FP2 presence sensors by zone priority and routes audio
#      to the nearest available speaker. No target parameter needed.
#
#      Example automation YAML:
#        action: pyscript.tts_queue_speak
#        data:
#          text: "You have a meeting in 30 minutes."
#          voice: "tts.elevenlabs_quark_text_to_speech"
#          priority: 3
#          target_mode: "presence"
#
#      Optional: fallback_speaker="media_player.xxx" plays when no sensor sees
#      anyone or presence is down, before the house no-presence speaker.
#
#   2. Explicit Speaker: target_mode="explicit" + target="media_player.xxx"
#      Bypass zone routing — always play on the specified speaker.
#
#      Example automation YAML:
#        action: pyscript.tts_queue_speak
#        data:
#          text: "Goodnight."
#          voice: "tts.home_assistant_cloud"
#          priority: 3
#          target_mode: "explicit"
#          target: "media_player.bathroom_sonos"
#
#   Other modes: "broadcast" (all speakers), "source_room" (trigger room).
# ─────────────────────────────────────────────────────────────────────────────


def _fire_not_queued(metadata, priority, reason):
    """Announce that an item is finished because it never played.

    Callers wait on `tts_queue_item_completed` keyed by their own `metadata`
    tag instead of guessing a delay long enough for speech. But several paths
    below return BEFORE anything is enqueued -- test mode, the
    `ai_tts_queue_active` kill switch, validation failures, a full ambient
    queue, an unexpected exception. Since 2026-12-20 _process_queue() also uses
    it for items that were held during a phone call (reason "held"), were too
    old ("too_old"), met a busy speaker ("speaker_busy") or had nothing left to
    say ("nothing_to_say"). On those paths the normal completion event
    at the end of playback never fires, so a caller waiting on its tag would
    block for its entire timeout: a bedtime routine sitting for 90s with the
    lamp still on, where its old fixed delay would have moved on in 5s.

    Firing here closes that gap once, at the source, instead of making every
    caller defensively inspect the response. Two properties keep it safe for
    the existing consumers:
      * `completed=False` -- reactive_banter.yaml matches
        `event_data: {completed: true}`, so it correctly ignores these.
      * `speaker=""` -- theatrical_mode.py's handler guards on a non-empty
        speaker before counting a completion, so these cannot inflate its
        per-speaker tally. No speaker has been resolved at any of these points
        anyway.
    """
    meta = dict(metadata) if isinstance(metadata, dict) else {}
    for _rk in ("completed", "priority", "speaker", "reason"):
        meta.pop(_rk, None)
    try:
        event.fire(  # noqa: F821
            "tts_queue_item_completed",
            completed=False,
            priority=priority,
            speaker="",
            reason=reason,
            **meta,
        )
    except Exception as exc:  # telemetry must never break the caller
        log.warning("tts_queue: could not fire not-queued event: %s", exc)  # noqa: F821


@service(supports_response="only")  # noqa: F821
async def tts_queue_speak(
    text: str = "",
    voice: str = "",
    priority: int = 3,
    cache: str = "none",
    target_mode: str = "presence",
    target: str = "",
    volume_level: float = None,
    announce: bool = True,
    duck: bool = True,
    chime_path: str = "",
    chime_duration_ms: int = 0,
    media_file: str = "",
    voice_id: str = "",
    restore_volume: bool = False,
    volume_restore_delay: int = 8,
    agent: str = "",
    metadata=None,
    fallback_speaker: str = "",
    max_age_minutes=None,
):
    """
    yaml
    name: TTS Queue Speak
    description: >-
      Enqueue TTS or audio for prioritized playback through the centralized
      audio pipeline. Handles presence-aware speaker targeting,
      priority preemption, and broadcast.
    fields:
      text:
        name: Text
        description: TTS message to speak.
        required: false
        selector:
          text:
      voice:
        name: Voice
        description: TTS entity (e.g., tts.elevenlabs_quark_text_to_speech).
        required: false
        selector:
          text:
      priority:
        name: Priority
        description: "0=emergency, 1=alert, 2=normal, 3=low, 4=ambient"
        default: 3
        selector:
          number:
            min: 0
            max: 4
      cache:
        name: Cache
        description: "Cache strategy (reserved): static, daily, session, none"
        default: none
        selector:
          select:
            options: [static, daily, session, none]
      target_mode:
        name: Target Mode
        description: "Speaker targeting: presence, explicit, broadcast, source_room"
        default: presence
        selector:
          select:
            options: [presence, explicit, broadcast, source_room]
      target:
        name: Target
        description: Media player entity (required for explicit/source_room).
        required: false
        selector:
          entity:
            domain: media_player
      volume_level:
        name: Volume Level
        description: Volume 0.0-1.0 (optional).
        required: false
        selector:
          number:
            min: 0
            max: 1
            step: 0.05
      announce:
        name: Announce
        description: Enable ducking/announce mode.
        default: true
        selector:
          boolean:
      duck:
        name: Duck
        description: >-
          Enable duck_manager volume ducking for background media.
          When false, duck_manager is not called — useful for callers
          that manage their own ducking (e.g. banter). Announce mode
          on the speaker is unaffected.
        default: true
        selector:
          boolean:
      chime_path:
        name: Chime Path
        description: Audio file to play before the TTS speech (e.g. agent jingle).
        required: false
        selector:
          text:
      chime_duration_ms:
        name: Chime Duration (ms)
        description: Duration of the chime in milliseconds. When provided, the queue waits this long (plus buffer) before starting TTS. 0 = use default buffer only.
        required: false
        default: 0
        selector:
          number:
            min: 0
            max: 30000
      media_file:
        name: Media File
        description: Raw audio file instead of TTS (bypasses text/voice).
        required: false
        selector:
          text:
      voice_id:
        name: Voice ID
        description: ElevenLabs voice override ID (e.g., from pipeline tts_voice). Passed as options.voice to tts.speak.
        required: false
        selector:
          text:
      restore_volume:
        name: Restore Volume
        description: Save the speaker's current volume before TTS and restore it after playback. Only applies when volume_level is set > 0.
        default: false
        selector:
          boolean:
      volume_restore_delay:
        name: Volume Restore Delay
        description: Seconds to wait after TTS before restoring volume (only used when no duck session is active).
        default: 8
        selector:
          number:
            min: 1
            max: 30
      metadata:
        name: Metadata
        description: >-
          Caller metadata dict passed through to the tts_queue_item_completed
          event after playback finishes. Enables downstream coordination
          (e.g. reactive banter waits for notification TTS to complete).
        required: false
        selector:
          object:
      fallback_speaker:
        name: Fallback speaker
        description: >-
          Presence mode only. Plays here when no presence sensor sees anyone
          or presence is down, before the house no-presence speaker and the
          default speaker. Used even when the house reads as away, so pass it
          only for on-demand requests. Skipped when unavailable. Empty = no
          change.
        required: false
        selector:
          entity:
            domain: media_player
      max_age_minutes:
        name: Too old after (minutes)
        description: >-
          Don't say it any more when it had to wait longer than this, for
          example during a phone call. 0 = never too old. Empty or "house" =
          the house-wide setting (input_number.ai_tts_max_age_minutes);
          alerts (priority 0 and 1) are then never too old.
        required: false
        selector:
          number:
            min: 0
            max: 1440
            mode: box
    """
    # Returns: {status, op, queue_length?, priority?, speaker?, held?, preempted?, test_mode?, cache_hit?, cache_key?, error?, reason?}  # noqa: E501
    # held=True: queued, but somebody is on the phone, so it isn't spoken now.
    # Every early return below must release waiters via _fire_not_queued(), or a
    # caller waiting on its metadata tag blocks for its full timeout instead of
    # its old fixed delay. See that function for why this is fixed here rather
    # than in each caller.
    if _is_test_mode():
        log.info("tts_queue [TEST]: would enqueue TTS text=%s voice=%s", text[:50] if text else "", voice)  # noqa: F821
        _fire_not_queued(metadata, priority, "test_mode_skip")
        return {"status": "test_mode_skip"}

    if state.get("input_boolean.ai_tts_queue_active") == "off":  # noqa: F821
        _fire_not_queued(metadata, priority, "disabled")
        return {"status": "disabled", "op": "tts_queue_speak"}

    if not text and not media_file:
        _fire_not_queued(metadata, priority, "missing_text_or_media")
        return {"status": "error", "op": "tts_queue_speak",
                "error": "text or media_file required"}
    if text and not voice:
        _fire_not_queued(metadata, priority, "missing_voice")
        return {"status": "error", "op": "tts_queue_speak",
                "error": "voice required when text is provided"}

    try:
        priority = max(0, min(4, int(priority)))
        if cache not in ("static", "daily", "session", "none"):
            cache = "none"
        if target_mode not in ("presence", "explicit", "broadcast", "source_room"):
            target_mode = "presence"

        if priority == PRIORITY_AMBIENT:
            ambient_count = _queue_count_by_priority_sync(PRIORITY_AMBIENT)
            if ambient_count >= _get_max_ambient():
                log.debug(f"tts_queue: ambient dropped ({ambient_count} in queue)")  # noqa: F821
                _fire_not_queued(metadata, priority, "ambient_queue_full")
                return {"status": "dropped", "op": "tts_queue_speak",
                        "reason": "ambient_queue_full"}

        test_mode = state.get("input_boolean.ai_test_mode") == "on"  # noqa: F821
        resolved_speaker = await _resolve_speaker(
            target_mode, target or None, fallback_speaker
        )

        # Detect announce-native speakers (Sonos/ESP) — these handle their
        # own ducking via announce mode, so playback detection uses a
        # time estimate instead of state polling.
        can_announce = False
        if isinstance(resolved_speaker, str):
            try:
                # Use dot-notation for reliable attribute read —
                # state.getattr() may return 0 for supported_features
                # on some integrations (Sonos).
                feat = int(state.get(resolved_speaker + ".supported_features") or 0)  # noqa: F821
                can_announce = bool(feat & FEATURE_ANNOUNCE)
                log.info(  # noqa: F821
                    f"tts_queue: can_announce={can_announce} announce={announce} "
                    f"for {resolved_speaker} (features={feat})"
                )
            except Exception as exc:
                log.warning(  # noqa: F821
                    f"tts_queue: announce detection failed "
                    f"for {resolved_speaker}: {exc}"
                )
        elif announce:
            log.info(  # noqa: F821
                f"tts_queue: announce-native skipped — "
                f"resolved_speaker is list: {resolved_speaker}"
            )
        announce_native = bool(announce and can_announce)

        _parsed_meta = metadata if isinstance(metadata, dict) else {}

        item = {
            "text": text or None, "voice": voice or None,
            "priority": priority, "cache": cache,
            "target_mode": target_mode, "resolved_speaker": resolved_speaker,
            "volume_level": volume_level, "announce": announce,
            "duck": duck, "announce_native": announce_native, "can_announce": can_announce,
            "chime_path": chime_path or None,
            "chime_duration_ms": int(chime_duration_ms) if chime_duration_ms else 0,
            "media_file": media_file or None,
            "voice_id": voice_id or None, "agent": agent or "",
            "restore_volume": restore_volume, "volume_restore_delay": volume_restore_delay,
            "test_mode": test_mode, "added_at": time.time(),
            "max_age_minutes": _parse_max_age(max_age_minutes),
            "metadata": _parsed_meta,
        }

        queue_len = _queue_add_sync(item)
        preempted = await _maybe_preempt(priority)
        event.fire("tts_queue_item_added")  # noqa: F821
        _set_result("queued", op="tts_queue_speak", queue_length=queue_len, priority=priority)

        speaker_display = resolved_speaker if isinstance(resolved_speaker, str) else resolved_speaker[0]
        result = {
            "status": "queued", "op": "tts_queue_speak",
            "queue_length": queue_len, "priority": priority,
            "speaker": speaker_display, "preempted": preempted,
            "test_mode": test_mode, "held": _is_holding(priority),
        }
        if cache != "none" and text and voice:
            key = await _cache_key(text, voice)
            hit = await _cache_check(key)
            result["cache_hit"] = hit is not None
            result["cache_key"] = key
        return result

    except Exception as exc:
        log.error("tts_queue_speak failed: %s: %s", type(exc).__name__, exc)  # noqa: F821
        _set_result("error", op="tts_queue_speak", error=str(exc))
        # The item may or may not have been enqueued before the throw. Firing an
        # extra not-queued event is harmless (waiters are one-shot, and a real
        # completion later is simply ignored); NOT firing strands any waiter for
        # its whole timeout.
        _fire_not_queued(metadata, priority, "exception")
        return {"status": "error", "op": "tts_queue_speak", "error": str(exc)}


# ── I-38: Queue Clear / Stop Services ─────────────────────────────────────────

@service(supports_response="optional")  # noqa: F821
async def tts_queue_clear(target: str = ""):
    """
    yaml
    name: TTS Queue Clear
    description: >-
      Remove pending items from the queue. If target is specified, only
      remove items targeting that speaker. Returns count of removed items.
    fields:
      target:
        name: Target
        description: "Media player entity to filter (empty = clear all)"
        required: false
        selector:
          text:
    """
    if _is_test_mode():
        log.info("tts_queue [TEST]: would clear queue target=%s", target)  # noqa: F821
        return {"status": "test_mode_skip"}

    # Returns: {status, op, cleared}
    with _queue_lock:
        if not target:
            count = len(_queue)
            _queue.clear()
        else:
            before = len(_queue)
            _queue[:] = [
                item for item in _queue
                if item.get("resolved_speaker") != target
            ]
            count = before - len(_queue)

    log.info(f"tts_queue: cleared {count} items (target={target or 'all'})")  # noqa: F821
    _set_result("idle", op="queue_clear", cleared=count)
    return {"status": "ok", "op": "tts_queue_clear", "cleared": count}


@service(supports_response="optional")  # noqa: F821
async def tts_queue_stop(target: str = ""):
    """
    yaml
    name: TTS Queue Stop
    description: >-
      Stop current playback and clear the queue. If target is specified,
      only stop/clear items for that speaker.
    fields:
      target:
        name: Target
        description: "Media player entity to stop (empty = stop all)"
        required: false
        selector:
          text:
    """
    if _is_test_mode():
        log.info("tts_queue [TEST]: would stop playback target=%s", target)  # noqa: F821
        return {"status": "test_mode_skip"}

    # Returns: {status, op, cleared}
    global _preempted

    # Stop current playback if it matches target
    with _queue_lock:
        cur = _current_item
    if cur:
        current_speaker = cur.get("resolved_speaker", "")
        if not target or current_speaker == target:
            with _queue_lock:
                _preempted = True
            await _stop_playback(current_speaker)

    # Clear matching items from queue
    result = await tts_queue_clear(target=target)
    log.info(f"tts_queue: stopped (target={target or 'all'})")  # noqa: F821
    return {"status": "ok", "op": "tts_queue_stop",
            "cleared": result.get("cleared", 0)}


# ── Cache Generate Service ────────────────────────────────────────────────────

@service(supports_response="only")  # noqa: F821
async def tts_cache_generate(
    text: str = "",
    voice: str = "",
    cache: str = "static",
):
    """
    yaml
    name: TTS Cache Generate
    description: >-
      Generate TTS and save to cache without playing audibly.
      Useful for pre-warming the cache with static phrases.
    fields:
      text:
        name: Text
        description: TTS message to generate and cache.
        required: true
        selector:
          text:
      voice:
        name: Voice
        description: TTS entity (e.g., tts.elevenlabs_quark_text_to_speech).
        required: true
        selector:
          text:
      cache:
        name: Cache
        description: "Cache tier: static, daily, session"
        default: static
        selector:
          select:
            options: [static, daily, session]
    """
    if _is_test_mode():
        log.info("tts_queue [TEST]: would generate TTS cache for text=%s", text[:50] if text else "")  # noqa: F821
        return {"status": "test_mode_skip"}

    if not text or not voice:
        return {"status": "error", "op": "tts_cache_generate",
                "error": "text and voice required"}
    if cache not in ("static", "daily", "session"):
        cache = "static"

    key = await _cache_key(text, voice)
    hit = await _cache_check(key)
    if hit:
        return {"status": "already_cached", "op": "tts_cache_generate", "key": key}

    # Play to default speaker at volume 0 to trigger HA's TTS generation
    default = _get_default_speaker()
    await _play_tts(speaker=default, text=text, voice=voice, volume_level=0.0)
    await asyncio.sleep(1.0)  # Give HA time to write cache file

    saved = await _try_populate_cache(text, voice, key, cache)
    return {
        "status": "cached" if saved else "generation_failed",
        "op": "tts_cache_generate", "key": key,
    }


# ── Speaker Config Rebuild Service ────────────────────────────────────────────

@service(supports_response="only")  # noqa: F821
async def tts_rebuild_speaker_config():
    """
    yaml
    name: TTS Rebuild Speaker Config
    description: >-
      Scan media_player entities for area-assigned speakers, merge with
      existing tts_speaker_config.json, and write back. Invalidates the
      speaker cache so the next TTS call picks up the new config.
      Called automatically on startup, or manually when speaker setup changes.
    """
    if _is_test_mode():
        log.info("tts_queue [TEST]: would rebuild speaker config")  # noqa: F821
        return {"status": "test_mode_skip"}

    result = await _rebuild_speaker_config()
    await _ensure_speaker_cache()  # reload + republish sensor.ai_tts_speaker_map
    _set_result("ok", **result)
    return result


# ── I-33: Budget Counter Persistence ─────────────────────────────────────────

_budget_save_counter: int = 0  # track calls since last save


async def _budget_restore_from_l2() -> bool:
    """Restore budget counters from L2 memory on startup.

    Retries with exponential backoff if memory.py isn't loaded yet.
    """
    delays = [2, 4, 8]  # seconds — 3 attempts
    today = datetime.now().strftime("%Y-%m-%d")

    for attempt, delay in enumerate(delays):
        try:
            result = await hass.services.async_call(  # noqa: F821
                "pyscript", "memory_get",
                {"key": f"budget_counters:{today}"},
                blocking=True, return_response=True,
            )
            if result and result.get("value"):
                import json as _json
                counters = _json.loads(result["value"])

                # I-33 Phase 2: Extract and restore breakdown before counter loop
                breakdown = counters.pop("_breakdown", None)
                if breakdown:
                    try:
                        await service.call(  # noqa: F821
                            "pyscript", "budget_breakdown_restore",
                            data=breakdown,
                        )
                    except Exception as bex:
                        log.warning(f"tts_queue: breakdown restore failed: {bex}")  # noqa: F821

                # Restore snapshot sensors from L2 (secondary backup)
                snapshots = counters.pop("_snapshots", None)
                if snapshots:
                    for eid, val in snapshots.items():
                        try:
                            await service.call("pyscript", "set_sensor_value",  # noqa: F821
                                               entity_id=eid, value=str(val))
                        except Exception:
                            pass

                # Restore each counter (Bug fix: use set_sensor_value,
                # not input_number — these are state.set() sensors post-Phase 3)
                for entity_id, val in counters.items():
                    try:
                        await service.call("pyscript", "set_sensor_value",  # noqa: F821
                                           entity_id=entity_id, value=str(val))
                    except Exception:
                        pass
                log.info(  # noqa: F821
                    f"tts_queue: restored budget counters from L2 "
                    f"({len(counters)} entries)"
                )
                return True
            else:
                log.info("tts_queue: no budget counters in L2 for today")  # noqa: F821
                return True  # No data is OK — fresh day
        except NameError:
            # memory.py not loaded yet
            if attempt < len(delays) - 1:
                log.info(  # noqa: F821
                    f"tts_queue: memory.py not ready, retrying in {delay}s "
                    f"(attempt {attempt + 1}/{len(delays)})"
                )
                await asyncio.sleep(delay)
            else:
                log.warning(  # noqa: F821
                    "tts_queue: budget restore failed after 3 attempts "
                    "(memory.py not loaded) — starting with zero counters"
                )
                return False
        except Exception as exc:
            log.warning(f"tts_queue: budget restore failed: {exc}")  # noqa: F821
            return False
    return False


async def _budget_save_to_l2() -> None:
    """Save current budget counters + breakdown to L2 for persistence."""
    try:
        today = datetime.now().strftime("%Y-%m-%d")
        counters = {
            "sensor.ai_llm_calls_today": float(
                state.get("sensor.ai_llm_calls_today") or 0  # noqa: F821
            ),
            "sensor.ai_tts_calls_today": float(
                state.get("sensor.ai_tts_calls_today") or 0  # noqa: F821
            ),
            "sensor.ai_llm_tokens_today": float(
                state.get("sensor.ai_llm_tokens_today") or 0  # noqa: F821
            ),
            "sensor.ai_tts_chars_today": float(
                state.get("sensor.ai_tts_chars_today") or 0  # noqa: F821
            ),
            "sensor.ai_stt_calls_today": float(
                state.get("sensor.ai_stt_calls_today") or 0  # noqa: F821
            ),
            "sensor.ai_model_cost_today": float(
                state.get("sensor.ai_model_cost_today") or 0  # noqa: F821
            ),
            "sensor.ai_music_generations_today": float(
                state.get("sensor.ai_music_generations_today") or 0  # noqa: F821
            ),
        }
        import json as _json

        # I-33 Phase 2: Include per-agent breakdown
        breakdown_raw = state.getattr("sensor.ai_budget_breakdown") or {}  # noqa: F821
        breakdown = breakdown_raw.get("breakdown", {})
        counters["_breakdown"] = breakdown

        # Include midnight snapshots for secondary restore
        counters["_snapshots"] = {
            "sensor.ai_openrouter_usage_midnight": str(
                state.get("sensor.ai_openrouter_usage_midnight") or "0"  # noqa: F821
            ),
            "sensor.ai_elevenlabs_chars_midnight": str(
                state.get("sensor.ai_elevenlabs_chars_midnight") or "0"  # noqa: F821
            ),
            "sensor.ai_serper_credits_midnight": str(
                state.get("sensor.ai_serper_credits_midnight") or "0"  # noqa: F821
            ),
        }

        await hass.services.async_call(  # noqa: F821
            "pyscript", "memory_set",
            {
                "key": f"budget_counters:{today}",
                "value": _json.dumps(counters),
                "scope": "system",
                "tags": "budget,counters,daily",
                "force_new": True,
            },
            blocking=True, return_response=True,
        )
    except Exception as exc:
        log.warning(f"tts_queue: budget save to L2 failed: {exc}")  # noqa: F821


# ── TTS Test Mode: Pipeline Swap (ElevenLabs ↔ HA Cloud) ─────────────────────
# When ai_tts_test_mode toggles ON, all ElevenLabs pipelines swap to HA Cloud
# via HA internal API (async_update_pipeline). Original configs backed up to
# pipeline_tts_backup.json. Toggle OFF restores originals.

_PIPELINE_BACKUP = Path("/config/pyscript/pipeline_tts_backup.json")
_HA_CLOUD_ENGINE = "tts.home_assistant_cloud"
_HA_CLOUD_VOICE = "DavisNeural"
_HA_CLOUD_LANG = "en-US"


@pyscript_executor  # noqa: F821
def _save_pipeline_backup(data):
    import json as _json
    with open("/config/pyscript/pipeline_tts_backup.json", "w") as f:
        _json.dump(data, f, indent=2)


@pyscript_executor  # noqa: F821
def _load_pipeline_backup():
    import json as _json
    try:
        with open("/config/pyscript/pipeline_tts_backup.json", "r") as f:
            return _json.load(f)
    except FileNotFoundError:
        return None


@pyscript_executor  # noqa: F821
def _delete_pipeline_backup():
    import os as _os
    try:
        _os.remove("/config/pyscript/pipeline_tts_backup.json")
    except OSError:
        pass


@state_trigger("input_boolean.ai_tts_test_mode")  # noqa: F821
async def _on_tts_test_mode_changed(**kwargs):
    new_state = kwargs.get("value", "")
    enable = new_state == "on"
    log.info(  # noqa: F821
        "tts_queue: TTS test mode %s — swapping pipelines",
        "ENABLED" if enable else "DISABLED",
    )
    try:
        from homeassistant.components.assist_pipeline.pipeline import (
            async_get_pipelines,
            async_update_pipeline,
        )

        pipelines = async_get_pipelines(hass)  # noqa: F821

        if enable:
            # Collect originals FIRST — backup must exist before any swap
            backup = {}
            to_swap = []
            for p in pipelines:
                if "elevenlabs" not in (p.tts_engine or "").lower():
                    continue
                backup[p.id] = {
                    "name": p.name,
                    "tts_engine": p.tts_engine,
                    "tts_voice": p.tts_voice or "",
                    "tts_language": p.tts_language or "",
                }
                to_swap.append(p)

            if not to_swap:
                log.info("tts_queue: no ElevenLabs pipelines to swap")  # noqa: F821
                return

            # Write backup BEFORE modifying any pipeline
            _save_pipeline_backup(backup)

            updated = []
            for p in to_swap:
                await async_update_pipeline(
                    hass,  # noqa: F821
                    p,
                    tts_engine=_HA_CLOUD_ENGINE,
                    tts_voice=_HA_CLOUD_VOICE,
                    tts_language=_HA_CLOUD_LANG,
                )
                updated.append(p.name)

            log.info(  # noqa: F821
                "tts_queue: pipelines swapped to HA Cloud: %d (%s)",
                len(updated), ", ".join(updated),
            )
        else:
            backup = _load_pipeline_backup()
            if not backup:
                log.warning("tts_queue: no backup file — nothing to restore")  # noqa: F821
                return

            pipe_map = {p.id: p for p in pipelines}
            restored = []
            for pid, cfg in backup.items():
                p = pipe_map.get(pid)
                if not p:
                    continue
                await async_update_pipeline(
                    hass,  # noqa: F821
                    p,
                    tts_engine=cfg["tts_engine"],
                    tts_voice=cfg["tts_voice"],
                    tts_language=cfg.get("tts_language", "en"),
                )
                restored.append(cfg["name"])

            _delete_pipeline_backup()
            log.info(  # noqa: F821
                "tts_queue: pipelines restored to ElevenLabs: %d (%s)",
                len(restored), ", ".join(restored),
            )
    except Exception as e:
        log.error("tts_queue: pipeline swap error: %s", e)  # noqa: F821


# ── Startup ───────────────────────────────────────────────────────────────────

@time_trigger("startup")  # noqa: F821
async def tts_queue_startup():
    _ensure_result_entity_name(force=True)
    # Load TTS entity remap (deferred from module level to avoid blocking event loop)
    global _TTS_ENTITY_REMAP, _PROFILE_TO_AGENT, _VOICE_UUID_TO_PROFILE
    global _satellite_players, _sonos_players
    try:
        _TTS_ENTITY_REMAP, _PROFILE_TO_AGENT, _VOICE_UUID_TO_PROFILE = await _build_tts_remap()
        if _TTS_ENTITY_REMAP:
            log.info(  # noqa: F821
                f"tts_queue: dynamic remap loaded — {len(_TTS_ENTITY_REMAP)} entities: "
                f"{list(_TTS_ENTITY_REMAP.keys())}"
            )
    except Exception as e:
        log.warning(f"tts_queue: remap init failed ({e}) — old entities pass through unchanged")  # noqa: F821
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log.error(f"tts_queue: failed to create cache dir: {e}")  # noqa: F821

    # Rebuild speaker config from registry + existing file
    await _rebuild_speaker_config()
    # Load the speaker cache now (it would otherwise load at the first
    # announcement) so sensor.ai_tts_speaker_map exists at boot.
    await _ensure_speaker_cache()

    # Speaker types: where "playing" can be speech, and where it is always music
    try:
        speaker_types = _discover_speaker_types_sync(ENTITY_REGISTRY_FILE)
        _satellite_players = set(speaker_types["satellites"])
        _sonos_players = set(speaker_types["sonos"])
        log.info(  # noqa: F821
            f"tts_queue: satellite players (end on the playback edge): "
            f"{sorted(_satellite_players)}; Sonos (own announcement volume): "
            f"{sorted(_sonos_players)}"
        )
    except Exception as e:
        log.warning(f"tts_queue: speaker type discovery failed ({e}) — estimate only")  # noqa: F821

    # I-33: Restore budget counters from L2 (with retry backoff)
    await _budget_restore_from_l2()

    _set_result("idle", op="startup", cache_dir=str(CACHE_DIR))

    # TTS Test Mode: auto-restore pipelines if backup exists but toggle is OFF
    # Handles crash/restart during an active test session.
    try:
        test_on = state.get("input_boolean.ai_tts_test_mode") == "on"  # noqa: F821
        backup = _load_pipeline_backup()
        if backup and not test_on:
            log.info(  # noqa: F821
                "tts_queue: orphaned TTS test backup found — auto-restoring %d pipelines",
                len(backup),
            )
            from homeassistant.components.assist_pipeline.pipeline import (
                async_get_pipelines as _agp,
                async_update_pipeline as _aup,
            )
            pipe_map = {p.id: p for p in _agp(hass)}  # noqa: F821
            restored = []
            for pid, cfg in backup.items():
                p = pipe_map.get(pid)
                if not p:
                    continue
                await _aup(
                    hass, p,  # noqa: F821
                    tts_engine=cfg["tts_engine"],
                    tts_voice=cfg["tts_voice"],
                    tts_language=cfg.get("tts_language", "en"),
                )
                restored.append(cfg["name"])
            _delete_pipeline_backup()
            log.info(  # noqa: F821
                "tts_queue: auto-restored %d pipelines to ElevenLabs (%s)",
                len(restored), ", ".join(restored),
            )
        elif backup and test_on:
            log.info(  # noqa: F821
                "tts_queue: TTS test mode still ON after restart — "
                "backup retained (%d pipelines), toggle OFF to restore",
                len(backup),
            )
    except Exception as e:
        log.error("tts_queue: TTS test mode startup check failed: %s", e)  # noqa: F821

    log.info("tts_queue.py loaded — queue idle")  # noqa: F821


# ── I-33: Periodic Budget Save (every 30 min) ───────────────────────────────

@time_trigger("cron(*/30 * * * *)")  # noqa: F821
async def _budget_periodic_save():
    """Save budget counters to L2 every 30 minutes."""
    await _budget_save_to_l2()


# ── Daily Housekeeping ────────────────────────────────────────────────────────

@time_trigger("cron(0 0 * * *)")  # noqa: F821
async def tts_queue_daily_housekeeping():
    try:
        # Read cache eviction helpers with safe defaults
        try:
            static_days = int(float(state.get("input_number.ai_tts_cache_static_max_days") or 90))  # noqa: F821
        except (ValueError, TypeError):
            static_days = 90
        try:
            max_mb = int(float(state.get("input_number.ai_tts_cache_max_size_mb") or 500))  # noqa: F821
        except (ValueError, TypeError):
            max_mb = 500
        try:
            protect_hrs = float(state.get("input_number.ai_tts_cache_protect_hours") or 1.0)  # noqa: F821
        except (ValueError, TypeError):
            protect_hrs = 1.0
        d = await _cache_cleanup_daily()
        e = await _cache_cleanup_expired(static_max_age_days=static_days)
        s = await _cache_evict_by_size(max_size_mb=max_mb, protect_age_hours=protect_hrs)
        h = await _ha_tts_cleanup(max_age_days=static_days, protect_age_hours=protect_hrs)
        log.info(f"tts_queue housekeeping: daily={d}, expired={e}, size_evicted={s}, ha_tts={h}")  # noqa: F821
    except Exception as ex:
        log.error(f"tts_queue housekeeping cache cleanup failed: {ex}")  # noqa: F821
    try:
        state.set("sensor.ai_tts_cache_hits_today", 0,  # noqa: F821
                  new_attributes={"icon": "mdi:cached", "friendly_name": "AI TTS Cache Hits Today"})
        state.set("sensor.ai_tts_calls_today", 0,  # noqa: F821
                  new_attributes={"icon": "mdi:message-processing", "friendly_name": "AI TTS Calls Today"})
    except Exception as ex:
        log.error(f"tts_queue housekeeping counter reset failed: {ex}")  # noqa: F821


# ── Stuck Queue Watchdog ─────────────────────────────────────────────────────

@time_trigger("cron(* * * * *)")  # noqa: F821
async def _tts_queue_stuck_watchdog():
    """Detect and recover from stuck queue processor (every 60 s)."""
    global _processing, _current_item
    if not _processing:
        return
    stuck_minutes = _helper_float("input_number.ai_tts_stuck_timeout_minutes", 2.0)
    stuck_timeout = stuck_minutes * 60  # convert to seconds
    now = time.monotonic()
    elapsed = now - _processing_started_at if _processing_started_at > 0 else 0
    since_last = now - _last_item_completed_at if _last_item_completed_at > 0 else elapsed

    if elapsed > stuck_timeout and since_last > stuck_timeout:
        log.error(  # noqa: F821
            "tts_queue: STUCK detected — processing=%s for %.0fs, "
            "last item completed %.0fs ago. Force-clearing.",
            _processing, elapsed, since_last,
        )
        with _queue_lock:
            _processing = False
            _current_item = None
        _set_result("idle", op="stuck_recovery", stuck_duration_s=round(elapsed))
        event.fire(  # noqa: F821
            "ai_tts_queue_stuck",
            duration_s=round(elapsed),
            since_last_item_s=round(since_last),
        )
