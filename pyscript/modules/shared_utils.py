"""Shared utility functions for pyscript modules.

Helper functions shared across multiple pyscript modules.
Imported via: from shared_utils import build_result_entity_name, load_entity_config
Imported via: from shared_utils import discover_persons, get_person_slugs, get_person_tracker, get_person_config
Imported via: from shared_utils import normalize_owner, present_persons, attribution_owner
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

_CONFIG_PATH = Path("/config/pyscript/entity_config.yaml")
_config_cache: dict | None = None


def load_entity_config() -> dict:
    """Load entity_config.yaml. Cached after first read.

    Returns the full config dict, or empty dict on error.
    Call reload_entity_config() to force re-read after file changes.
    """
    global _config_cache
    if _config_cache is not None:
        return _config_cache
    # If already on a worker thread (e.g. via asyncio.to_thread), read directly.
    # Otherwise, dispatch Path bound methods to a thread pool to avoid HA
    # blocking-call warning.  Only native CPython methods (_CONFIG_PATH.exists,
    # _CONFIG_PATH.read_text) are submitted — pyscript-defined functions return
    # coroutines in a thread context and must not be passed to the pool.
    if threading.current_thread() is not threading.main_thread():
        try:
            if not _CONFIG_PATH.exists():
                import logging
                logging.getLogger(__name__).warning(
                    "shared_utils: entity_config.yaml not found at %s", _CONFIG_PATH
                )
                _config_cache = {}
                return _config_cache
            _config_cache = yaml.safe_load(_CONFIG_PATH.read_text()) or {}
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error(
                "shared_utils: failed to load entity_config.yaml: %s", exc
            )
            _config_cache = {}
    else:
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                if not pool.submit(_CONFIG_PATH.exists).result(timeout=5):
                    import logging
                    logging.getLogger(__name__).warning(
                        "shared_utils: entity_config.yaml not found at %s",
                        _CONFIG_PATH,
                    )
                    _config_cache = {}
                    return _config_cache
                raw = pool.submit(_CONFIG_PATH.read_text).result(timeout=5)
            _config_cache = yaml.safe_load(raw) or {}
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error(
                "shared_utils: thread pool config read failed: %s", exc
            )
            _config_cache = {}
    return _config_cache


def reload_entity_config() -> dict:
    """Force re-read of entity_config.yaml. Returns the new config."""
    global _config_cache
    _config_cache = None
    return load_entity_config()





_LAST_INTERACTION = "sensor.ai_last_interaction"


def set_last_interaction(**kwargs):
    """Update sensor.ai_last_interaction with partial updates.

    Only non-empty kwargs are applied; other attributes are preserved.
    Valid kwargs: agent_name, agent_entity, topic, handoff_reason, handoff_source.
    """
    try:
        attrs = state.getattr(_LAST_INTERACTION) or {}  # noqa: F821
    except Exception:
        attrs = {}
    try:
        cur = state.get(_LAST_INTERACTION) or ""  # noqa: F821
    except Exception:
        cur = ""
    state.set(  # noqa: F821
        _LAST_INTERACTION,
        value=kwargs.get("agent_name") or cur,
        new_attributes={
            "agent_entity": kwargs.get("agent_entity") or attrs.get("agent_entity", ""),
            "topic": kwargs.get("topic") or attrs.get("topic", ""),
            "handoff_reason": kwargs.get("handoff_reason") or attrs.get("handoff_reason", ""),
            "handoff_source": kwargs.get("handoff_source") or attrs.get("handoff_source", ""),
            "friendly_name": "AI Last Interaction",
            "icon": "mdi:account-voice",
        },
    )


def parse_csv_helper(entity_id: str, prefix: str = "") -> list:
    """Read a CSV input_text helper and return a list of stripped, non-empty values.

    Args:
        entity_id: Full entity ID of the input_text helper.
        prefix: Optional domain prefix to auto-prepend (e.g. "media_player.").

    Returns:
        List of strings. Empty list on error or if helper is unavailable.
    """
    try:
        raw = state.get(entity_id) or ""  # noqa: F821
        if raw and raw not in ("unknown", "unavailable", ""):
            result = []
            for s in raw.split(","):
                s = s.strip()
                if s:
                    if prefix and not s.startswith(prefix):
                        s = prefix + s
                    result.append(s)
            return result
    except Exception:
        pass
    return []


# ── Person Discovery (Task 22) ──────────────────────────────────────────────

_persons_cache: dict | None = None
_persons_cache_ts: float = 0.0
_PERSONS_CACHE_TTL = 300  # 5 minutes


def discover_persons() -> dict[str, dict]:
    """Discover persons from HA person.* entities, overlay non-discoverable config.

    Returns: {"your_user": {"entity_id": "person.your_user", "friendly_name": "Your User",
              "trackers": ["device_tracker.phone"], "state": "home",
              "slug": "your_user", "calendar": "...", "notify_service": "...", ...}, ...}
    """
    global _persons_cache, _persons_cache_ts
    now = time.monotonic()
    if _persons_cache is not None and (now - _persons_cache_ts) < _PERSONS_CACHE_TTL:
        return _persons_cache

    # Discover from person.* entities
    persons = {}
    try:
        for eid in state.names("person"):  # noqa: F821
            slug = eid.split(".", 1)[1]
            attrs = state.getattr(eid) or {}  # noqa: F821
            persons[slug] = {
                "entity_id": eid,
                "slug": slug,
                "friendly_name": attrs.get("friendly_name", slug.title()),
                "trackers": attrs.get("device_trackers", []),
                "state": state.get(eid),  # noqa: F821
            }
    except Exception:
        pass

    # Overlay non-discoverable config from entity_config.yaml
    cfg = load_entity_config()
    overlay = cfg.get("persons", {})
    for slug, pdata in persons.items():
        pdata.update(overlay.get(slug, {}))

    _persons_cache = persons
    _persons_cache_ts = now
    return persons


def reload_persons() -> dict[str, dict]:
    """Force cache invalidation and re-discover persons."""
    global _persons_cache
    _persons_cache = None
    return discover_persons()


def get_person_slugs() -> list[str]:
    """Return sorted list of person slugs (e.g. ['user1', 'user2'])."""
    return sorted(discover_persons().keys())


def get_person_tracker(slug: str) -> str | None:
    """Return the primary device tracker for a person slug, or None."""
    p = discover_persons().get(slug)
    return p["trackers"][0] if p and p.get("trackers") else None


def get_person_config(slug: str, key: str, default=None):
    """Return a config value for a person slug (e.g. 'calendar', 'notify_service')."""
    return discover_persons().get(slug, {}).get(key, default)


def present_persons() -> list[str]:
    """Return the sorted slugs of the persons who are home right now.

    Reads each live person.<slug> state (phone / tracker presence) and keeps
    the ones that are exactly "home". It bypasses the 5-minute
    discover_persons() cache, because presence changes faster than that.
    A person entity that disappears while it is read is skipped.

    Returns [] when nobody is home or no person exists. Never raises.
    Used for per-audience attribution (music_taste play counts).
    """
    try:
        names = state.names("person")  # noqa: F821
    except Exception:
        return []
    slugs = []
    for eid in names:
        try:
            cur = state.get(eid)  # noqa: F821
        except NameError:
            continue  # removed since state.names() listed it
        if cur == "home":
            slug = str(eid).split(".", 1)[-1]
            if slug and slug not in slugs:
                slugs.append(slug)
    return sorted(slugs)


# ── Entity Name Helper ──────────────────────────────────────────────────────

def build_result_entity_name(entity_id: str) -> dict:
    """Build a friendly_name dict from a sensor/result entity ID.

    Args:
        entity_id: Full entity ID (e.g. "sensor.ai_duck_manager_result").

    Returns:
        Dict with "friendly_name" key for use in state.set(new_attributes=...).
    """
    tail = entity_id.split(".")[-1]
    parts = [part.capitalize() for part in tail.split("_") if part]
    return {"friendly_name": " ".join(parts) or tail}


# ── Active User Resolution ─────────────────────────────────────────────────

def resolve_active_user() -> str:
    """Resolve active user via identity confidence (highest wins).

    Falls back to first person from discover_persons() if no confidence
    data available. A person without a sensor.identity_confidence_<slug>
    counts as confidence 0 (state.get raises NameError for a missing entity).
    """
    best_slug, best_conf = "", 0
    for eid in state.names("person"):  # noqa: F821
        slug = eid.split(".", 1)[1]
        try:
            conf = int(float(state.get(f"sensor.identity_confidence_{slug}") or 0))  # noqa: F821
        except (NameError, TypeError, ValueError):
            conf = 0
        if conf > best_conf:
            best_slug, best_conf = slug, conf
    if not best_slug:
        slugs = get_person_slugs()
        best_slug = slugs[0] if slugs else ""
    return best_slug


# ── Memory Owner Resolution (QS-5) ───────────────────────────────────────

# Scopes whose rows belong to nobody unless the caller names an owner: shared
# rows are readable by every person, module rows by every module. memory.py
# keeps identical copies (_SHARED_SCOPES / _MODULE_SCOPES): keep them equal.
MEMORY_SHARED_SCOPES = ("household", "session", "couple")
MEMORY_MODULE_SCOPES = ("system", "music")


def normalize_owner(raw: str = "", valid=None) -> str:
    """Normalize an owner string to a sorted, comma-joined set of slugs.

    Splits on ",", strips and lowercases each part, drops empty parts (and,
    when valid is given, parts not in it), removes duplicates and sorts:
    "Bob, alice" -> "alice,bob", "alice,,ALICE" -> "alice", " , " -> "".
    Pure: reads no state, and never raises for str or None input.

    Args:
        raw: Owner string, e.g. "alice" or "bob,alice". None counts as "".
        valid: Optional list, tuple or set of allowed slugs (compared
            lowercased; a comma-joined string also works). None keeps all.
    """
    allowed = None
    if valid is not None:
        if isinstance(valid, str):
            valid = valid.split(",")
        allowed = []
        for v in valid:
            v_norm = str(v or "").strip().lower()
            if v_norm:
                allowed.append(v_norm)
    parts = []
    for part in str(raw or "").split(","):
        p = part.strip().lower()
        if not p or p in parts:
            continue
        if allowed is not None and p not in allowed:
            continue
        parts.append(p)
    return ",".join(sorted(parts))


def attribution_owner(slugs) -> str:
    """Owner string for a group of persons, e.g. from present_persons().

    [] -> "", ["alice"] -> "alice", ["bob", "alice"] -> "alice,bob".
    A single string is read as an owner string and normalized.
    """
    if isinstance(slugs, str):
        return normalize_owner(slugs)
    return normalize_owner(",".join([str(s) for s in (slugs or []) if s]))


def resolve_memory_owner(explicit_owner: str = "", scope: str = "user") -> str:
    """Resolve owner for a memory operation.

    Priority:
      1. Explicit owner parameter (normalized with normalize_owner), in any
         scope.
      2. Empty string for shared scopes (household/session/couple) and
         module scopes (system/music): those rows belong to nobody.
      3. Auto-resolve from identity confidence (user scope, or an empty or
         unknown scope).
    """
    owner = normalize_owner(explicit_owner)
    if owner:
        return owner
    sc = str(scope or "").strip().lower()
    if sc in MEMORY_SHARED_SCOPES or sc in MEMORY_MODULE_SCOPES:
        return ""
    return resolve_active_user()


def resolve_memory_owner_with_confidence(
    explicit_owner: str = "", scope: str = "user"
) -> tuple:
    """Resolve owner with certainty flag for dual-occupancy safety.

    Same owner rules as resolve_memory_owner(). A missing
    sensor.occupancy_mode counts as not dual, and a missing identity sensor
    as confidence 0, instead of raising NameError.

    Returns:
        (owner_slug: str, is_certain: bool)
        is_certain is False when occupancy is dual and the confidence
        gap between the top two persons is below 20 points.
    """
    owner = normalize_owner(explicit_owner)
    if owner:
        return owner, True
    sc = str(scope or "").strip().lower()
    if sc in MEMORY_SHARED_SCOPES or sc in MEMORY_MODULE_SCOPES:
        return "", True
    try:
        occ = str(state.get("sensor.occupancy_mode") or "")  # noqa: F821
    except NameError:
        occ = ""
    if occ != "dual":
        return resolve_active_user(), True
    # Dual mode — check confidence gap
    scores = {}
    for eid in state.names("person"):  # noqa: F821
        slug = eid.split(".", 1)[1]
        try:
            scores[slug] = int(
                float(state.get(f"sensor.identity_confidence_{slug}") or 0)  # noqa: F821
            )
        except (NameError, TypeError, ValueError):
            scores[slug] = 0
    if len(scores) >= 2:
        ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        gap = ranked[0][1] - ranked[1][1]
        if gap < 20:
            return ranked[0][0], False  # uncertain
    return resolve_active_user(), True



# ── Session Memory: who a conversation belongs to (2026-12-06) ──────────────
#
# Used by conversation_sensor.py (saving turns and summaries) and memory.py
# (recalling an agent's own past sessions into its prompt, and filtering
# agents' own searches). Identity here is presence (phones, router), not
# voice: with one person home the conversation is theirs; when the house
# can't tell (several people home, or nobody detected) the user's choice in
# input_select.ai_session_memory_when_unsure decides. Guests: never saved.
# resolve_memory_owner_with_confidence() is deliberately NOT used: in dual
# occupancy it calls a 20-point identity-confidence gap "certain", and that
# gap is a presence gap, not knowledge of who is speaking.

SESSION_MEMORY_POLICY_ENTITY = "input_select.ai_session_memory_when_unsure"
SESSION_MEMORY_ASSUME_ENTITY = "input_text.ai_session_memory_assume_person"
SESSION_POLICY_NONE = "Don't save or recall"
SESSION_POLICY_EVERYONE = "Save and recall for everyone home"
SESSION_POLICY_ASSUME = "Assume one person"


def session_people_rule(occupancy, persons_home, policy, assume, primary_user, valid) -> list:
    """Pure rule: the person slugs a conversation belongs to right now.

    occupancy: sensor.occupancy_mode state (solo_<slug> | dual | away | guest).
    persons_home: its `persons` attribute (list of slugs).
    policy, assume, primary_user: the helper values.
    valid: the household's person slugs.
    Returns a sorted list; [] means: don't save, and recall nothing.
    Reads no state, so the offline harness can test every branch.
    """
    allowed = []
    for v in valid or []:
        s = str(v or "").strip().lower()
        if s and s not in allowed:
            allowed.append(s)
    occ = str(occupancy or "").strip().lower()
    if occ.startswith("solo_"):
        slug = occ[5:]
        if slug in allowed:
            return [slug]
        return []
    if occ not in ("dual", "away"):
        return []  # guest, unknown, unavailable
    pol = str(policy or "").strip()
    if pol == SESSION_POLICY_EVERYONE:
        home = []
        for p in persons_home or []:
            s = str(p or "").strip().lower()
            if s in allowed and s not in home:
                home.append(s)
        return sorted(home)
    if pol == SESSION_POLICY_ASSUME:
        who = str(assume or "").strip().lower()
        if who in ("", "unknown", "unavailable", "none"):
            who = str(primary_user or "").strip().lower()
        if who in allowed:
            return [who]
        return []
    return []  # SESSION_POLICY_NONE, blank or unknown policy


def session_people() -> list:
    """The person slugs the current conversation belongs to (session_people_rule)."""
    try:
        occ = state.get("sensor.occupancy_mode")  # noqa: F821
        attrs = state.getattr("sensor.occupancy_mode") or {}  # noqa: F821
    except NameError:
        occ = ""
        attrs = {}
    home = attrs.get("persons") or []
    if isinstance(home, str):
        home = [p.strip(" '\"") for p in home.strip("[]").split(",")]
    values = {}
    for eid in (
        SESSION_MEMORY_POLICY_ENTITY,
        SESSION_MEMORY_ASSUME_ENTITY,
        "input_text.ai_primary_user",
    ):
        try:
            values[eid] = state.get(eid)  # noqa: F821
        except NameError:
            values[eid] = ""
    return session_people_rule(
        occ,
        home,
        values[SESSION_MEMORY_POLICY_ENTITY],
        values[SESSION_MEMORY_ASSUME_ENTITY],
        values["input_text.ai_primary_user"],
        get_person_slugs(),
    )
