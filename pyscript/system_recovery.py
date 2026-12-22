"""System Recovery Engine — event-driven self-healing for AI subsystems.

system_health.py reports a category whose grade drops. This engine then runs one
routine for every category:

    confirm → repair → check → retry → alert

- Confirm: wait, run the health check again, stop if the fault is gone.
- Repair: reload only what is broken — the dead pyscript module
  (`pyscript.reload` with global_ctx="file.<module>") or the integration's config
  entry. Never global_ctx="*": that reloads this engine too and wipes its
  counters, so a lasting fault would reload everything forever without an alert.
  A plain `pyscript.reload` is no option either: it skips files that are loaded
  and unchanged, so a module that loaded but broke stays broken.
  Reload nothing that still runs: a module loses what it keeps in memory (the
  speech queue: messages held during a phone call), an integration takes all its
  entities down. So a config entry is reloaded only on the last try, after
  checking again first, and not twice within an hour for the same fault. Home
  Assistant Cloud never is. The speech queue's module is reloaded when it's gone,
  or when somebody starts the repair by hand.
- Check: run the health check again. Only a grade of 1.0 counts as repaired.
- Retry with exponential backoff, up to the hourly limit. Then alert, once.

One loop handles all categories, because one dead module fails two or three of
them at the same time: it is reloaded once per round and alerted once.

Events fired:
  ai_recovery_completed  category, action, attempts
  ai_recovery_exhausted  repair tried and failed
  ai_recovery_alert      nothing here can repair it
  The last two carry: category, also (categories with the same cause), attempts,
  grade, problem (what is broken), advice (what to do).

Sensor:  sensor.ai_system_recovery_status
Service: pyscript.recovery_run (manual trigger, supports_response: optional)
Cron:    every 5 min (clears alerted categories that work again; watches system_health)
Startup: 120 s after HA start (after system_health's first check)
"""

import asyncio
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from shared_utils import build_result_entity_name

# ─── Constants ────────────────────────────────────────────────────────────────

RESULT_ENTITY = "sensor.ai_system_recovery_status"
KILL_SWITCH = "input_boolean.ai_system_recovery_enabled"
MAX_RETRIES_HELPER = "input_number.ai_recovery_max_retries_per_hour"
BASE_BACKOFF_HELPER = "input_number.ai_recovery_base_backoff_seconds"
HEALTH_SENSOR = "sensor.ai_system_health"
HEALTH_SERVICE = "system_health_check"
HEALTH_CONTEXT = "file.system_health"
OWN_CONTEXT = "file.system_recovery"
ENTITY_REGISTRY_FILE = "/config/.storage/core.entity_registry"
MAX_BACKOFF_SECONDS = 600  # 10 min cap
VERIFY_DELAY_SECONDS = 60  # what a module gets to start; system_health waits as long after boot
MAX_UNKNOWN_CHECKS = 3     # checks without a grade for a category before it is let go
LOOP_TASK = "system_recovery_repair_loop"
# Integrations self-repair never reloads. Home Assistant Cloud also carries remote
# access, Alexa and Google, and reconnects by itself after an internet outage.
NEVER_RELOAD = ("cloud",)
QUEUE_CONTEXT = "file.tts_queue"

# Log policy: log.warning for faults, repairs and alerts (the default log level
# hides info), log.info for startup and quiet endings.

# Recovery playbooks — action per health category. The order matters for alerts:
# when one cause fails several categories, the first one listed gets the alert.
PLAYBOOKS = {
    "tts_queue": {"action": "reload_modules", "description": "Reload the TTS queue module"},
    "services": {"action": "reload_modules", "description": "Reload the modules whose services are missing"},
    "status_sensors": {"action": "reload_modules", "description": "Reload the modules whose sensors are missing"},
    "pipeline_entities": {"action": "reload_config_entry", "description": "Check again, then reload the voice engine's integration once"},
    "memory_db": {"action": "recheck", "description": "Check again; memory.py repairs its own write failures"},
    "json_configs": {"action": "alert_only", "description": "Cannot auto-fix corrupted JSON"},
    "helpers": {"action": "alert_only", "description": "Missing helpers need a config reload or restart"},
}


# ─── Standard sensor pattern ─────────────────────────────────────────────────

result_entity_name: dict[str, str] = {}


def _ensure_result_entity_name(force: bool = False) -> None:
    global result_entity_name
    if force or not result_entity_name:
        result_entity_name = build_result_entity_name(RESULT_ENTITY)


def _set_result(state_value: str = "ok", **attrs: Any) -> None:
    _ensure_result_entity_name()
    attrs.update(result_entity_name)
    state.set(RESULT_ENTITY, value=state_value, new_attributes=attrs)  # noqa: F821


# ─── Kill switch + helpers ───────────────────────────────────────────────────

def _is_enabled() -> bool:
    try:
        return state.get(KILL_SWITCH) != "off"  # noqa: F821
    except Exception:
        return True


def _helper_float(entity_id: str, default: float) -> float:
    try:
        val = state.get(entity_id)  # noqa: F821
        if val and val not in ("unknown", "unavailable", ""):
            return float(val)
    except Exception:
        pass
    return default


# ─── Recovery state ──────────────────────────────────────────────────────────

_repairs: dict[str, list[float]] = {}   # category → monotonic times of repairs (last hour)
_rechecks: dict[str, int] = {}          # category → rounds without anything to repair
_unknown: dict[str, int] = {}           # category → checks in a row without a grade
_active_recoveries: set[str] = set()    # categories the loop is working on
_confirmed: set[str] = set()            # of those: seen failing by a check of our own
_repaired: set[str] = set()             # of those: something was reloaded for it this time
_manual: set[str] = set()               # of those: started by hand, so the kill switch doesn't stop them
_circuit_breaker: dict[str, list] = {}  # alerted category → what was broken at that moment
_loop_running: bool = False
_last_result: dict[str, str] = {}


def _recent_repairs(category: str) -> int:
    """Count this category's repairs in the last hour."""
    now = time.monotonic()
    recent = [t for t in _repairs.get(category, []) if now - t < 3600]
    _repairs[category] = recent
    return len(recent)


def _tries(category: str) -> int:
    return _recent_repairs(category) + _rechecks.get(category, 0)


def _attempts(category: str, details: dict) -> int:
    """Count the repairs to report, leaving out those for an earlier, other fault."""
    if category in _repaired or _broken_items(details):
        return _recent_repairs(category)
    return 0


def _max_tries() -> int:
    return max(1, int(_helper_float(MAX_RETRIES_HELPER, 3.0)))


def _next_delay() -> float:
    """Return base × 2^tries of the category that has had the fewest tries."""
    fewest = min([_tries(c) for c in _active_recoveries] or [0])
    base = _helper_float(BASE_BACKOFF_HELPER, 60.0)
    return min(base * (2 ** fewest), MAX_BACKOFF_SECONDS)


def _note(category: str, result: str) -> None:
    """Remember the last outcome for the status sensor."""
    global _last_result
    _last_result = {
        "last_category": category,
        "last_result": result,
        "last_result_at": datetime.now().isoformat(timespec="seconds"),
    }


def _update_sensor() -> None:
    """Update the recovery status sensor with current state."""
    if _active_recoveries:
        sensor_state = "recovering"
    elif _circuit_breaker:
        sensor_state = "exhausted"
    else:
        sensor_state = "idle"
    _set_result(
        sensor_state,
        active_recoveries=sorted(_active_recoveries),
        circuit_broken=sorted(_circuit_breaker),
        total_attempts_1h=sum([_recent_repairs(c) for c in list(_repairs)]),
        **_last_result,
    )


# ─── Reading the health check ────────────────────────────────────────────────

def _sensor_grade(category: str) -> float | None:
    """Read a category grade from the health sensor; None when it has none."""
    try:
        attrs = state.getattr(HEALTH_SENSOR) or {}  # noqa: F821
        return float(attrs[f"{category}_grade"])
    except Exception:
        return None


def _grade(cats: dict, category: str) -> float | None:
    """Read a category grade from a health check result; None when it has none."""
    try:
        return float(cats[category]["grade"])
    except Exception:
        return None


async def _run_health_check() -> dict:
    """Run a fresh health check and return its categories ({}: no result).

    When the call itself fails, that failure is the evidence: pyscript services
    aren't running, or system_health isn't loaded. Both are a `services` fault.
    """
    if not service.has_service("pyscript", HEALTH_SERVICE):  # noqa: F821
        return {"services": {
            "grade": 0.5,
            "potentially_missing": [HEALTH_SERVICE],
            "modules": [HEALTH_CONTEXT],
        }}
    try:
        result = await service.call("pyscript", HEALTH_SERVICE, return_response=True)  # noqa: F821
    except Exception as exc:
        log.warning("system_recovery: the health check call failed: %s", exc)  # noqa: F821
        attrs = {}
        try:
            attrs = state.getattr(HEALTH_SENSOR) or {}  # noqa: F821
        except Exception:
            pass
        return {"services": {
            "grade": 0.0,
            "calls_failing": str(exc)[:160] or type(exc).__name__,
            "bad_descriptions": list(attrs.get("services_bad_descriptions") or []),
            "modules": [],
        }}
    cats = (result or {}).get("categories")
    return cats if isinstance(cats, dict) else {}


def _broken_items(details: dict) -> list:
    """Name what is broken, to notice later that something else broke too.

    `errors` is left out: those sensors come and go.
    """
    items = []
    for key in ("modules", "bad_descriptions", "missing", "unavailable", "invalid"):
        items.extend(details.get(key) or [])
    return sorted(set(items))


# ─── Texts for the alert ─────────────────────────────────────────────────────

def _names(items: list, limit: int = 5) -> str:
    text = ", ".join([str(i) for i in items[:limit]])
    return f"{text} and {len(items) - limit} more" if len(items) > limit else text


def _describe(category: str, details: dict) -> tuple:
    """Return (problem, advice) in plain words."""
    files = [m.split(".", 1)[-1] + ".py" for m in (details.get("modules") or [])]
    module_advice = "Restart Home Assistant."
    if files:
        module_advice = (
            f"Look for errors about {_names(files)} in the Home Assistant log and fix or restore the file. "
            "If the file is fine, restart Home Assistant."
        )

    if category == "services":
        if details.get("bad_descriptions"):
            return (
                f"pyscript actions fail: the description of {_names(details['bad_descriptions'])} is broken",
                "Its `fields:` entry is empty or invalid. Fix that, then restart Home Assistant; a reload is not enough.",
            )
        if details.get("calls_failing"):
            return (
                f"pyscript actions are listed but fail when called: {details['calls_failing']}",
                "Restart Home Assistant. If that doesn't help, look for pyscript errors in the log.",
            )
        return (
            f"missing actions ({_names(files)}): {_names(details.get('potentially_missing') or [])}",
            module_advice,
        )
    if category == "status_sensors":
        parts = []
        if details.get("missing"):
            parts.append(f"missing status sensors: {_names(details['missing'])}")
        if details.get("errors"):
            parts.append(f"status sensors reporting an error: {_names(details['errors'])}")
        if not files:
            module_advice = "Look for errors from these modules in the Home Assistant log."
        return "; ".join(parts) or "status sensors not working", module_advice
    if category == "tts_queue":
        if details.get("state") == "error":
            return (
                f"the last spoken message failed: {details.get('error') or 'no details'}",
                "Look for \"tts_queue_speak failed\" in the Home Assistant log. "
                "This clears with the next message that is spoken. If every message fails, run "
                "pyscript.recovery_run with category tts_queue: that restarts the speech queue "
                "and drops the messages waiting in it.",
            )
        return f"the speech queue isn't working (state: {details.get('state', 'unknown')})", module_advice
    if category == "pipeline_entities":
        broken = (details.get("missing") or []) + (details.get("unavailable") or [])
        return (
            f"voice entities missing or unavailable: {_names(broken)}",
            "Check the integration in Settings → Devices & services, its API key and the internet connection.",
        )
    if category == "memory_db":
        if not details.get("exists", True):
            return "the memory database file is missing", "Restore memory.db from a backup."
        if not details.get("responsive", True):
            return (
                f"the memory database doesn't answer: {details.get('error', 'no details')}",
                "Restart Home Assistant. If that doesn't help, restore memory.db from a backup.",
            )
        return "the memory database is over one of its size limits", "Run pyscript.memory_health_check for details."
    if category == "json_configs":
        return (
            f"settings files missing or not valid JSON: {_names(details.get('invalid') or [])}",
            "Fix the file or restore it from a backup.",
        )
    if category == "helpers":
        broken = (details.get("missing") or []) + (details.get("unavailable") or [])
        return (
            f"helpers missing: {_names(broken)}",
            "Check the helpers_input_*.yaml files, then reload the helpers or restart Home Assistant.",
        )
    return f"{category} is not working", "Look in the Home Assistant log."


# ─── Config entry resolver (AP-55 compliant) ────────────────────────────────

@pyscript_executor  # noqa: F821
def _resolve_config_entry_ids_sync(entity_ids: list[str]) -> list[str]:
    """Resolve entity_ids to unique config_entry_ids, without NEVER_RELOAD ones."""
    import json as _json

    registry_path = Path(ENTITY_REGISTRY_FILE)
    if not registry_path.exists():
        return []
    try:
        data = _json.loads(registry_path.read_text())
        entries = data.get("data", {}).get("entities", [])
        entry_ids = set()
        for ent in entries:
            eid = ent.get("entity_id", "")
            ce_id = ent.get("config_entry_id", "")
            if eid in entity_ids and ce_id and ent.get("platform") not in NEVER_RELOAD:
                entry_ids.add(ce_id)
        return sorted(entry_ids)
    except Exception:
        return []


# ─── Recovery actions ────────────────────────────────────────────────────────

async def _plan(category: str, details: dict) -> tuple:
    """Return (mode, targets): what can be done about this category right now.

    repair   reload the targets (pyscript contexts or config entry IDs)
    recheck  nothing to reload, but it may pass by itself: check again first
    alert    nothing to reload and it won't pass: say so
    """
    action = PLAYBOOKS[category]["action"]
    if action == "reload_modules":
        modules = [m for m in (details.get("modules") or []) if m != OWN_CONTEXT]
        if modules:
            return "repair", modules
        if category == "tts_queue" and category in _manual and not _recent_repairs(category):
            return "repair", [QUEUE_CONTEXT]
        # A sensor in "error" often recovers with the module's next run, the
        # speech queue's with the next message.
        return ("recheck" if category in ("status_sensors", "tts_queue") else "alert"), []
    if action == "reload_config_entry":
        # Mostly an internet or provider outage, which passes by itself. Reload
        # once an hour at most: on the last try, or at once when started by hand.
        last_try = _tries(category) >= _max_tries() - 1
        if _recent_repairs(category) or not (last_try or category in _manual):
            return "recheck", []
        broken = (details.get("missing") or []) + (details.get("unavailable") or [])
        entry_ids = []
        if broken and callable(_resolve_config_entry_ids_sync):
            entry_ids = await _resolve_config_entry_ids_sync(broken)
        return ("repair", entry_ids) if entry_ids else ("recheck", [])
    if action == "recheck":
        return "recheck", []
    return "alert", []


async def _reload(category: str, target: str) -> None:
    """Reload one target and wait for it. The health check judges the result.

    blocking=True is needed: without it pyscript doesn't wait, and a failed
    reload is never seen here.
    """
    try:
        if PLAYBOOKS[category]["action"] == "reload_config_entry":
            log.warning("system_recovery: %s — reloading config entry %s", category, target)  # noqa: F821
            await service.call(  # noqa: F821
                "homeassistant", "reload_config_entry", entry_id=target, blocking=True,
            )
        else:
            log.warning("system_recovery: %s — reloading %s", category, target)  # noqa: F821
            await service.call(  # noqa: F821
                "pyscript", "reload", global_ctx=target, blocking=True,
            )
    except Exception as exc:
        log.error("system_recovery: reloading %s failed: %s", target, exc)  # noqa: F821


# ─── Outcomes ────────────────────────────────────────────────────────────────

def _drop(category: str) -> None:
    """Stop working on a category."""
    _active_recoveries.discard(category)
    _confirmed.discard(category)
    _manual.discard(category)
    _repaired.discard(category)
    _rechecks.pop(category, None)
    _unknown.pop(category, None)


def _close_working(cats: dict) -> None:
    """Finish the active categories that are back at 1.0; let go of unreadable ones."""
    for category in sorted(_active_recoveries):
        grade = _grade(cats, category)
        if grade is None:
            # Not proof of anything, so no repair and no alert. A failing health
            # check has its own alert (packages/ai_system_health.yaml).
            _unknown[category] = _unknown.get(category, 0) + 1
            if _unknown[category] >= MAX_UNKNOWN_CHECKS:
                log.warning("system_recovery: '%s' can't be checked, stopping", category)  # noqa: F821
                _note(category, "stopped: the health check gives no grade")
                _drop(category)
            continue
        _unknown.pop(category, None)
        if grade < 1.0:
            continue
        attempts = _recent_repairs(category) if category in _repaired else 0
        if attempts:
            log.warning("system_recovery: '%s' repaired (repairs in the last hour: %d)", category, attempts)  # noqa: F821
            _note(category, "repaired")
        else:
            log.info("system_recovery: '%s' works again by itself", category)  # noqa: F821
            _note(category, "recovered by itself")
        _drop(category)
        event.fire(  # noqa: F821
            "ai_recovery_completed",
            category=category,
            action=PLAYBOOKS[category]["action"] if attempts else "none",
            attempts=attempts,
        )


def _covered_by(category: str, details: dict) -> str:
    """Return the alerted category that already covers this one, or ""."""
    modules = details.get("modules") or []
    if not modules or details.get("errors") or details.get("bad_descriptions") or details.get("calls_failing"):
        return ""
    for other, broken in _circuit_breaker.items():
        if other != category and all([m in broken for m in modules]):
            return other
    return ""


def _give_up(categories: list, cats: dict) -> None:
    """Alert for categories that can't be repaired, once per cause.

    A dead module fails `services`, usually `status_sensors`, and sometimes
    `tts_queue`. When everything broken in one category is already covered by
    another alert, it gets no alert of its own and is listed in `also`.
    """
    alerts = []
    also = {}
    for category in PLAYBOOKS:
        if category not in categories:
            continue
        details = cats.get(category) or {}
        owner = _covered_by(category, details)
        _circuit_breaker[category] = _broken_items(details)
        if owner:
            also.setdefault(owner, []).append(category)
        else:
            alerts.append(category)

    for category in alerts:
        details = cats.get(category) or {}
        attempts = _attempts(category, details)
        problem, advice = _describe(category, details)
        log.warning(  # noqa: F821
            "system_recovery: giving up on '%s' after %d repairs: %s", category, attempts, problem,
        )
        _note(category, f"not repaired: {problem}")
        event.fire(  # noqa: F821
            "ai_recovery_exhausted" if attempts else "ai_recovery_alert",
            category=category,
            also=also.get(category, []),
            attempts=attempts,
            grade=_grade(cats, category),
            problem=problem,
            advice=advice,
        )
    for category in categories:
        _drop(category)


# ─── Repair loop ─────────────────────────────────────────────────────────────

def _failing(cats: dict) -> list:
    """List the categories below 1.0 that haven't been alerted yet."""
    failing = []
    for category in PLAYBOOKS:
        grade = _grade(cats, category)
        if grade is not None and grade < 1.0 and category not in _circuit_breaker:
            failing.append(category)
    return failing


async def _repair_round(cats: dict) -> bool:
    """Do one round for every confirmed category. Return True if it repaired anything."""
    hopeless = []
    targets = {}  # target → category: each target is reloaded once, whoever asks
    for category in _failing(cats):
        if category not in _active_recoveries:
            # New to us: this check is the first sighting, the next one confirms it.
            _active_recoveries.add(category)
            _confirmed.add(category)
            continue
        _confirmed.add(category)
        if _tries(category) >= _max_tries():
            hopeless.append(category)
            continue
        mode, wanted = await _plan(category, cats[category])
        if mode == "alert":
            hopeless.append(category)
        elif mode == "recheck":
            _rechecks[category] = _rechecks.get(category, 0) + 1
        else:
            _repairs.setdefault(category, []).append(time.monotonic())
            _repaired.add(category)
            for target in wanted:
                targets.setdefault(target, category)
    if hopeless:
        _give_up(hopeless, cats)
    _update_sensor()
    for target, category in targets.items():
        await _reload(category, target)
    return bool(targets)


async def _repair_loop() -> None:
    """Confirm, repair, check and retry until nothing is left to work on."""
    global _loop_running
    task.unique(LOOP_TASK)  # noqa: F821  (ends a loop left over from before a reload)
    cancelled = False
    skip_wait = bool(_manual)
    try:
        while _active_recoveries:
            if not skip_wait:
                await asyncio.sleep(_next_delay())
            skip_wait = False
            if not _is_enabled():
                for category in list(_active_recoveries):
                    if category not in _manual:
                        _drop(category)
                if not _active_recoveries:
                    log.info("system_recovery: switched off, stopping")  # noqa: F821
                    break

            cats = await _run_health_check()
            _close_working(cats)
            repaired = await _repair_round(cats)

            if repaired:
                await asyncio.sleep(VERIFY_DELAY_SECONDS)
                cats = await _run_health_check()
                _close_working(cats)
                spent = [c for c in _failing(cats) if c in _confirmed and _tries(c) >= _max_tries()]
                if spent:
                    _give_up(spent, cats)
            _update_sensor()
    except asyncio.CancelledError:
        cancelled = True
        raise
    except Exception as exc:
        log.error("system_recovery: repair loop failed: %s", exc)  # noqa: F821
    finally:
        # Nothing may stay "recovering" without a loop behind it.
        _loop_running = False
        for category in list(_active_recoveries):
            _drop(category)
        if not cancelled:
            _update_sensor()


def _start(category: str, manual: bool = False) -> None:
    """Put a category on the list and make sure the loop runs."""
    global _loop_running
    _active_recoveries.add(category)
    if manual:
        _manual.add(category)
    _update_sensor()
    if not _loop_running:
        _loop_running = True
        task.create(_repair_loop)  # noqa: F821


# ─── Event handler ───────────────────────────────────────────────────────────

@event_trigger("ai_health_category_degraded")  # noqa: F821
async def _on_category_degraded(**kwargs):
    """Handle per-category degradation events from system_health.py."""
    if not _is_enabled():
        return
    category = kwargs.get("category", "")
    if category not in PLAYBOOKS or category in _active_recoveries or category in _circuit_breaker:
        return
    log.warning(  # noqa: F821
        "system_recovery: '%s' degraded (grade %s → %s), checking again before repairing",
        category, kwargs.get("old_grade"), kwargs.get("new_grade"),
    )
    _start(category)


# ─── Recovery probe cron ─────────────────────────────────────────────────────

@time_trigger("cron(*/5 * * * *)")  # noqa: F821
async def _recovery_probe():
    """Clear alerted categories that work again, and notice when system_health is gone.

    Clearing also runs while self-repair is switched off; starting a repair doesn't.
    """
    if _loop_running:
        return
    enabled = _is_enabled()
    if enabled and "services" not in _circuit_breaker:
        if not service.has_service("pyscript", HEALTH_SERVICE):  # noqa: F821
            log.warning("system_recovery: the health check is gone, checking again before repairing")  # noqa: F821
            _start("services")
            return
    if not _circuit_breaker:
        return

    cats = await _run_health_check()
    for category in list(_circuit_breaker):
        grade = _grade(cats, category)
        if grade is None:
            continue
        if grade >= 1.0:
            _circuit_breaker.pop(category, None)
            _repairs.pop(category, None)
            log.warning("system_recovery: '%s' works again", category)  # noqa: F821
            _note(category, "works again")
            event.fire("ai_recovery_completed", category=category, action="none", attempts=0)  # noqa: F821
            continue
        known = _circuit_breaker[category]
        new = [i for i in _broken_items(cats[category]) if i not in known]
        if new and enabled:
            # The grade may not drop a second time, so nothing else would report this.
            log.warning("system_recovery: '%s' has a new fault: %s", category, ", ".join(new))  # noqa: F821
            _circuit_breaker.pop(category, None)
            _repairs.pop(category, None)
            _start(category)
    _update_sensor()


# ─── Manual trigger service ──────────────────────────────────────────────────

@service(supports_response="optional")  # noqa: F821
async def recovery_run(category: str = ""):
    """
    yaml
    name: Recovery Run
    description: >-
      Start the repair of one health category in the background, also when
      self-repair is switched off or has given up on it. Without a category it
      only returns the current status (system_health uses that as its test call).
    fields:
      category:
        description: >-
          Health category to repair (status_sensors, services, tts_queue,
          pipeline_entities, memory_db, json_configs, helpers)
        example: "status_sensors"
    """
    if not category:
        return {
            "status": "recovering" if _active_recoveries else "idle",
            "active": sorted(_active_recoveries),
            "circuit_broken": sorted(_circuit_breaker),
            "playbooks": list(PLAYBOOKS),
        }
    if category not in PLAYBOOKS:
        return {"error": f"Unknown category: {category}", "available": list(PLAYBOOKS)}

    _circuit_breaker.pop(category, None)
    _repairs.pop(category, None)
    _rechecks.pop(category, None)
    _start(category, manual=True)
    return {"status": "triggered", "category": category}


# ─── Startup ─────────────────────────────────────────────────────────────────

def _stop_old_loop() -> None:
    """End a repair loop that is still running from before a reload of this file."""
    task.unique(LOOP_TASK)  # noqa: F821


@time_trigger("startup")  # noqa: F821
async def system_recovery_startup():
    """Start idle, then pick up what system_health already found."""
    _ensure_result_entity_name(force=True)
    _set_result("idle", op="startup")
    task.create(_stop_old_loop)  # noqa: F821
    log.info("system_recovery: initializing, first look in 120 s")  # noqa: F821

    await asyncio.sleep(120)

    # A fault from before a reload of this module is not reported again.
    if _is_enabled():
        for category in PLAYBOOKS:
            grade = _sensor_grade(category)
            if grade is not None and grade < 1.0 and category not in _active_recoveries:
                _start(category)
    _update_sensor()
    log.info("system_recovery: loaded")  # noqa: F821
