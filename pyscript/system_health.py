"""System health self-diagnostic — aggregated boot-time + periodic validator.

Checks 7 categories: module status sensors, pyscript services (registered and
answering), helpers, pipeline entities, memory DB, JSON configs, TTS queue.
Weighted score maps to healthy / degraded / failing.

All check data is discovered dynamically at runtime:
  - Status sensors + services: scanned from /config/pyscript/*.py (RESULT_ENTITY + @service)
  - Helpers: scanned from /config/helpers_input_*.yaml (ai_* keys)
  - Pipeline entities: satellite_zones from entity_config.yaml + dispatcher attrs
  - JSON configs: listed in entity_config.yaml system_health.json_configs

A category below 1.0 lists in `modules` the pyscript contexts ("file.<name>")
whose module isn't running, so system_recovery.py can reload exactly those.

Sensor:  sensor.ai_system_health
Service: pyscript.system_health_check (supports_response: only)
Cron:    every 30 minutes
Startup: 60 s after EVENT_HOMEASSISTANT_STARTED
"""

import asyncio
import time
from datetime import datetime
from typing import Any

from shared_utils import build_result_entity_name, load_entity_config, reload_entity_config


# ─── Constants ────────────────────────────────────────────────────────────────

RESULT_ENTITY = "sensor.ai_system_health"
DB_PATH = "/config/memory.db"
PYSCRIPT_DIR = "/config/pyscript"
HELPERS_DIR = "/config"

# Category weights (sum = 100)
WEIGHTS = {
    "status_sensors": 30,
    "services": 25,
    "helpers": 15,
    "pipeline_entities": 10,
    "memory_db": 10,
    "json_configs": 5,
    "tts_queue": 5,
}

HEALTHY_THRESHOLD = 0.80
DEGRADED_THRESHOLD = 0.50

# A call without side effects: recovery_run without a category only returns the
# engine's status. It proves that pyscript services run, not just that they're listed.
PROBE_SERVICE = "recovery_run"
PROBE_TIMEOUT_S = 10

ICONS = {
    "healthy": "mdi:shield-check",
    "degraded": "mdi:shield-alert",
    "failing": "mdi:shield-off",
    "error": "mdi:shield-bug",
    "idle": "mdi:shield-sync",
}

# ─── State transition tracking ──────────────────────────────────────────────

_previous_state: str = "idle"
_previous_category_grades: dict[str, float] = {}


def _fire_transition_events(result: dict) -> None:
    """Fire events when overall state or per-category grades change."""
    global _previous_state, _previous_category_grades
    new_state = result.get("state", "error")
    new_score = result.get("score", 0)
    cats = result.get("categories", {})

    # Overall state transition
    if new_state != _previous_state and _previous_state != "idle":
        event.fire(  # noqa: F821
            "ai_health_transition",
            old_state=_previous_state,
            new_state=new_state,
            score=new_score,
            timestamp=result.get("ts", ""),
        )

    # Per-category degradation
    for cat, data in cats.items():
        new_grade = data.get("grade", 1.0)
        old_grade = _previous_category_grades.get(cat, 1.0)
        if new_grade < old_grade and new_grade < 1.0:
            event.fire(  # noqa: F821
                "ai_health_category_degraded",
                category=cat,
                old_grade=old_grade,
                new_grade=new_grade,
                details=data,
                score=new_score,
                timestamp=result.get("ts", ""),
            )

    _previous_state = new_state
    _previous_category_grades = {
        cat: data.get("grade", 1.0) for cat, data in cats.items()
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
    attrs["icon"] = ICONS.get(state_value, ICONS["idle"])
    state.set(RESULT_ENTITY, value=state_value, new_attributes=attrs)  # noqa: F821


def _safe_get(entity_id: str) -> str | None:
    """Get entity state, returning None on NameError (entity never registered)."""
    try:
        return state.get(entity_id)  # noqa: F821
    except NameError:
        return None


# ─── Executor functions (file I/O, DB — AP-55 compliant) ─────────────────────

@pyscript_executor  # noqa: F821
def _scan_pyscript_modules_sync() -> dict:
    """Scan /config/pyscript/*.py to discover RESULT_ENTITY sensors and @service functions.

    Returns:
        {
            "sensors": {"sensor.ai_dispatcher_status": "file.agent_dispatcher", ...},
            "services": {"pyscript.agent_dispatch": "file.agent_dispatcher", ...},
        }
    """
    import glob as _glob
    import os as _os
    import re as _re

    re_result = _re.compile(r'^\s*(?:_?RESULT_ENTITY)\s*=\s*["\']([^"\']+)["\']', _re.MULTILINE)
    re_service_deco = _re.compile(r'^@service\b')
    re_service_name = _re.compile(r'^@service\s*\(\s*["\'](\w+\.\w+)["\']')
    re_func_def = _re.compile(r'^(?:async\s+)?def\s+(\w+)\s*\(')

    sensors = {}
    services = {}

    for fpath in sorted(_glob.glob(f"{PYSCRIPT_DIR}/*.py")):
        fname = _os.path.basename(fpath)
        if fname.startswith("#"):
            continue  # pyscript doesn't load these
        module = f"file.{fname[:-3]}"
        try:
            with open(fpath, encoding="utf-8") as fh:
                content = fh.read()
        except Exception:
            continue

        # Extract RESULT_ENTITY
        m = re_result.search(content)
        if m:
            sensors[m.group(1)] = module

        # Extract @service functions, or the name given in @service("domain.name")
        lines = content.split("\n")
        for i, line in enumerate(lines):
            if not re_service_deco.match(line):
                continue
            named = re_service_name.match(line)
            if named:
                services[named.group(1)] = module
                continue
            # The def follows within a few lines (other decorators, a wrapped call)
            for j in range(i + 1, min(i + 8, len(lines))):
                fm = re_func_def.match(lines[j])
                if fm:
                    if not fm.group(1).startswith("_"):
                        services[f"pyscript.{fm.group(1)}"] = module
                    break

    return {"sensors": sensors, "services": services}


@pyscript_executor  # noqa: F821
def _scan_helper_files_sync() -> list:
    """Scan /config/helpers_input_*.yaml for ai_* helper entity IDs.

    Returns list of entity IDs like ["input_boolean.ai_dispatcher_enabled", ...].
    """
    import glob as _glob
    import re as _re

    re_top_key = _re.compile(r'^(ai_\w+)\s*:', _re.MULTILINE)
    # Map filename pattern to entity domain
    type_map = {
        "boolean": "input_boolean",
        "number": "input_number",
        "select": "input_select",
        "text": "input_text",
        "datetime": "input_datetime",
        "button": "input_button",
    }

    helpers = []
    for helper_type, domain in type_map.items():
        fpath = f"{HELPERS_DIR}/helpers_input_{helper_type}.yaml"
        try:
            with open(fpath, encoding="utf-8") as fh:
                content = fh.read()
        except FileNotFoundError:
            continue
        except Exception:
            continue
        for m in re_top_key.finditer(content):
            helpers.append(f"{domain}.{m.group(1)}")

    return helpers


@pyscript_executor  # noqa: F821
def _validate_json_configs_sync(config_paths: list) -> dict:
    """Validate JSON config files exist and parse correctly."""
    import json as _json
    import os as _os

    results = {}
    for fpath in config_paths:
        try:
            if not _os.path.exists(fpath):
                results[fpath] = {"valid": False, "error": "file not found"}
                continue
            with open(fpath, encoding="utf-8") as fh:
                data = _json.load(fh)
            if not isinstance(data, (dict, list)):
                results[fpath] = {"valid": False, "error": "not dict or list"}
                continue
            results[fpath] = {"valid": True, "entries": len(data)}
        except _json.JSONDecodeError as exc:
            results[fpath] = {"valid": False, "error": f"JSON parse: {exc}"}
        except Exception as exc:
            results[fpath] = {"valid": False, "error": str(exc)[:120]}
    return results


@pyscript_executor  # noqa: F821
def _check_memory_db_sync() -> dict:
    """Check memory DB exists and is responsive."""
    import os as _os
    import sqlite3 as _sqlite3

    result = {"exists": False, "responsive": False, "size_mb": 0.0}
    try:
        if not _os.path.exists(DB_PATH):
            return result
        result["exists"] = True
        result["size_mb"] = round(_os.path.getsize(DB_PATH) / (1024 * 1024), 2)
        conn = _sqlite3.connect(DB_PATH, timeout=5)
        try:
            cursor = conn.execute("SELECT COUNT(*) FROM mem")
            result["rows"] = cursor.fetchone()[0]
            result["responsive"] = True
        finally:
            conn.close()
    except Exception as exc:
        result["error"] = str(exc)[:120]
    return result


# ─── Category check functions ────────────────────────────────────────────────

def _pct_grade(bad: int, total: int) -> float:
    """Grade by percentage: <5% = pass, 5-15% = degraded, >15% = fail."""
    if total == 0 or bad == 0:
        return 1.0
    pct = bad / total
    if pct <= 0.05:
        return 1.0
    if pct <= 0.15:
        return 0.5
    return 0.0


def _modules_of(names: list, owners: dict) -> list:
    """Return the sorted pyscript contexts that own these sensors or services."""
    return sorted(set([owners[n] for n in names if n in owners]))


def _check_status_sensors(sensors: dict) -> dict:
    """Check all discovered module RESULT_ENTITY sensors are alive.

    A missing sensor means its module never started, so one is already a fault.
    "error" is often brief (a failed lookup), so that keeps the percentage grade.
    The speech queue's "error" is graded by _check_tts_queue, not here as well.
    """
    missing = []
    errors = []
    ok_count = 0
    for sid in sensors:
        val = _safe_get(sid)
        if val is None or val in ("unknown", "unavailable"):
            missing.append(sid)
        elif val == "error" and sid != "sensor.ai_tts_queue_status":
            errors.append(sid)
        else:
            ok_count += 1
    bad = len(missing) + len(errors)
    grade = _pct_grade(bad, len(sensors))
    if missing:
        grade = min(grade, 0.5)
    return {
        "grade": grade,
        "total": len(sensors),
        "ok": ok_count,
        "missing": missing[:10],
        "errors": errors[:10],
        "modules": _modules_of(missing, sensors),
    }


async def _bad_service_descriptions() -> list:
    """List services whose description has no valid `fields`.

    pyscript 3.0 reads every service's description whenever it starts one. A
    single `fields:` without content breaks every service it starts after that
    (2026-12-12: most of them, for 2.5 hours, while all were still listed).
    """
    from homeassistant.helpers.service import async_get_all_descriptions

    bad = []
    descriptions = await async_get_all_descriptions(hass)  # noqa: F821
    for domain, services in descriptions.items():
        for name, desc in services.items():
            if not isinstance(desc.get("fields", {}), dict):
                bad.append(f"{domain}.{name}")
    return bad


async def _call_probe() -> str:
    """Call the probe service; return "" when it answers, else the error."""
    try:
        await service.call("pyscript", PROBE_SERVICE, return_response=True)  # noqa: F821
        return ""
    except Exception as exc:
        return str(exc)[:160] or type(exc).__name__


async def _probe_service_calls() -> str:
    """Return "" when a pyscript service call works, else what went wrong."""
    if not service.has_service("pyscript", PROBE_SERVICE):  # noqa: F821
        return ""  # reported as missing already
    # In a task of its own: pyscript awaits a service call where it is written,
    # so asyncio.wait_for can't put a limit on it.
    probe = task.create(_call_probe)  # noqa: F821
    done, pending = await task.wait({probe}, timeout=PROBE_TIMEOUT_S)  # noqa: F821
    if pending:
        task.cancel(probe)  # noqa: F821
        return f"no answer within {PROBE_TIMEOUT_S} s"
    return probe.result() or ""


async def _check_services(services: dict) -> dict:
    """Check every @service function is registered, and that calls get through."""
    missing = []
    for full_name in services:
        domain, name = full_name.split(".", 1)
        if not service.has_service(domain, name):  # noqa: F821
            missing.append(full_name)

    bad_descriptions = []
    try:
        bad_descriptions = await _bad_service_descriptions()
    except Exception as exc:
        log.warning("system_health: service descriptions not checked: %s", exc)  # noqa: F821
    calls_failing = await _probe_service_calls()

    grade = 1.0
    if missing:
        grade = min(_pct_grade(len(missing), len(services)), 0.5)
    if bad_descriptions or calls_failing:
        grade = 0.0
    return {
        "grade": grade,
        "total": len(services),
        "ok": len(services) - len(missing),
        "potentially_missing": [n.removeprefix("pyscript.") for n in missing[:10]],
        "bad_descriptions": bad_descriptions[:10],
        "calls_failing": calls_failing,
        "modules": _modules_of(missing, services),
    }


def _check_helpers(helpers: list) -> dict:
    """Check discovered ai_* helpers exist and are not unavailable.

    "unknown" is normal for input_text (never set) and input_button (no
    persistent state) — only "unavailable" and None (missing) are problems.
    """
    missing = []
    unavailable = []
    ok_count = 0
    for eid in helpers:
        val = _safe_get(eid)
        if val is None:
            missing.append(eid)
        elif val == "unavailable":
            unavailable.append(eid)
        else:
            ok_count += 1  # "unknown" counted as ok
    bad = len(missing) + len(unavailable)
    return {
        "grade": _pct_grade(bad, len(helpers)),
        "total": len(helpers),
        "ok": ok_count,
        "missing": missing[:10],
        "unavailable": unavailable[:10],
    }


def _check_pipeline_entities(config: dict) -> dict:
    """Check pipeline infra: satellites from satellite_zones, TTS/STT from dispatcher.

    An unavailable TTS/STT engine counts as a fault; an unavailable satellite
    doesn't, because it may just be unplugged.
    """
    entities = []
    engines = []
    # Satellites — discovered from satellite_zones in entity_config.yaml
    for sat_id in (config.get("satellite_zones") or {}):
        entities.append(sat_id)
    # TTS/STT — read from dispatcher sensor attributes (populated by pipeline cache)
    disp_attrs = state.getattr("sensor.ai_dispatcher_status") or {}  # noqa: F821
    for key in ("tts_engine", "stt_engine"):
        engine = disp_attrs.get(key)
        if engine and engine not in entities:
            entities.append(engine)
            engines.append(engine)

    missing = []
    unavailable = []
    ok_count = 0
    for eid in entities:
        val = _safe_get(eid)
        # "unknown" is normal for TTS/STT entities — only None means unregistered
        if val is None:
            missing.append(eid)
        elif val == "unavailable" and eid in engines:
            unavailable.append(eid)
        else:
            ok_count += 1
    bad = len(missing) + len(unavailable)
    return {
        "grade": _pct_grade(bad, len(entities)),
        "total": len(entities),
        "ok": ok_count,
        "missing": missing[:10],
        "unavailable": unavailable[:10],
    }


def _check_tts_queue() -> dict:
    """Check TTS queue service alive + not in error state.

    "error" is the outcome of the last tts_queue_speak call; the next message
    clears it. The module runs, so it names no module to reload: a reload would
    drop the messages waiting in its memory, such as those held during a call.
    Speaker config file validity is covered by the json_configs category.
    """
    val = _safe_get("sensor.ai_tts_queue_status")
    registered = service.has_service("pyscript", "tts_queue_speak")  # noqa: F821
    module = ["file.tts_queue"]
    if not registered or val is None or val in ("unknown", "unavailable"):
        return {"grade": 0.0, "service": registered, "state": val or "missing", "modules": module}
    if val == "error":
        attrs = state.getattr("sensor.ai_tts_queue_status") or {}  # noqa: F821
        return {
            "grade": 0.5, "service": True, "state": val, "modules": [],
            "error": str(attrs.get("error") or "")[:160],
        }
    return {"grade": 1.0, "service": True, "state": val, "modules": []}


async def _check_json_configs(manifest: dict) -> dict:
    """Validate JSON config files (async wrapper for executor)."""
    paths = manifest.get("json_configs", [])
    if not paths:
        return {"grade": 1.0, "total": 0, "invalid": [], "details": {}}
    results = await _validate_json_configs_sync(paths)
    invalid = [p for p, r in results.items() if not r.get("valid")]
    grade = 1.0 if len(invalid) == 0 else (0.5 if len(invalid) == 1 else 0.0)
    return {
        "grade": grade,
        "total": len(paths),
        "invalid": invalid[:10],
        "details": results,
    }


async def _check_memory_db() -> dict:
    """Check memory DB exists, is responsive, threshold not exceeded."""
    db = await _check_memory_db_sync()
    if not db.get("exists"):
        return {"grade": 0.0, **db}
    if not db.get("responsive"):
        return {"grade": 0.0, **db}
    mem_attrs = state.getattr("sensor.memory_result") or {}  # noqa: F821
    threshold = str(mem_attrs.get("threshold_exceeded", "false")).lower() == "true"
    grade = 0.5 if threshold else 1.0
    return {"grade": grade, "threshold_exceeded": threshold, **db}


# ─── Orchestrator ─────────────────────────────────────────────────────────────

async def _run_health_check() -> dict:
    """Run all 7 checks and compute weighted score."""
    t0 = time.monotonic()

    # Dynamic discovery via file scanning (executor threads)
    scan_result = await _scan_pyscript_modules_sync()
    discovered_sensors = scan_result.get("sensors", {})
    discovered_services = scan_result.get("services", {})
    discovered_helpers = await _scan_helper_files_sync()

    # entity_config.yaml — only used for satellite_zones + json_configs
    full_config = load_entity_config()
    manifest = full_config.get("system_health", {})

    # Run all checks
    cats = {
        "status_sensors": _check_status_sensors(discovered_sensors),
        "services": await _check_services(discovered_services),
        "helpers": _check_helpers(discovered_helpers),
        "pipeline_entities": _check_pipeline_entities(full_config),
        "tts_queue": _check_tts_queue(),
    }
    cats["json_configs"] = await _check_json_configs(manifest)
    cats["memory_db"] = await _check_memory_db()

    # Weighted score
    total_weight = sum(WEIGHTS.values())
    score = sum([
        cats.get(cat, {}).get("grade", 0.0) * w
        for cat, w in WEIGHTS.items()
    ])
    score = round(score / total_weight, 3)

    if score >= HEALTHY_THRESHOLD:
        overall = "healthy"
    elif score >= DEGRADED_THRESHOLD:
        overall = "degraded"
    else:
        overall = "failing"

    return {
        "state": overall,
        "score": score,
        "categories": cats,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        "ts": datetime.now().isoformat(),
    }


def _build_sensor_attrs(result: dict) -> dict:
    """Flatten diagnostic dict into sensor-friendly attributes."""
    attrs = {
        "score": result.get("score", 0),
        "elapsed_ms": result.get("elapsed_ms", 0),
        "last_check": result.get("ts", ""),
    }
    for cat, data in result.get("categories", {}).items():
        attrs[f"{cat}_grade"] = data.get("grade", 0)
        if "total" in data:
            attrs[f"{cat}_total"] = data["total"]
        if "ok" in data:
            attrs[f"{cat}_ok"] = data["ok"]
        for key in (
            "missing", "errors", "potentially_missing", "unavailable", "invalid",
            "modules", "bad_descriptions",
        ):
            items = data.get(key, [])
            if items:
                attrs[f"{cat}_{key}"] = items[:10]
        if data.get("calls_failing"):
            attrs[f"{cat}_calls_failing"] = data["calls_failing"]
    return attrs


# ─── Service ──────────────────────────────────────────────────────────────────

@service(supports_response="only")  # noqa: F821
async def system_health_check():
    """
    yaml
    name: System Health Check
    description: >-
      Run a full diagnostic across all AI subsystems.  Returns per-category
      grades, weighted score, and overall state (healthy / degraded / failing).
      Updates sensor.ai_system_health with the result.
    """
    try:
        result = await _run_health_check()
        _set_result(result.get("state", "error"), **_build_sensor_attrs(result))
        _fire_transition_events(result)
        return result
    except Exception as exc:
        log.error("system_health_check failed: %s", exc)  # noqa: F821
        _set_result("error", error=str(exc)[:200])
        return {"state": "error", "error": str(exc)}


# ─── Triggers ─────────────────────────────────────────────────────────────────

@time_trigger("startup")  # noqa: F821
async def system_health_startup():
    """Initialize sensor and run first check after 60 s startup delay."""
    _ensure_result_entity_name(force=True)
    _set_result("idle", score=0, last_check="pending")
    log.info("system_health: sensor initialized, first check in 60 s")  # noqa: F821
    task.sleep(60)  # noqa: F821
    await asyncio.to_thread(reload_entity_config)
    try:
        result = await _run_health_check()
        overall = result.get("state", "error")
        _set_result(overall, **_build_sensor_attrs(result))
        _fire_transition_events(result)
        log.info(  # noqa: F821
            "system_health: startup check — %s (score %.3f)",
            overall, result.get("score", 0),
        )
    except Exception as exc:
        log.error("system_health: startup check failed: %s", exc)  # noqa: F821
        _set_result("error", error=str(exc)[:200])


@time_trigger("cron(*/30 * * * *)")  # noqa: F821
async def system_health_periodic():
    """Periodic health check every 30 minutes."""
    try:
        result = await _run_health_check()
        overall = result.get("state", "error")
        _set_result(overall, **_build_sensor_attrs(result))
        _fire_transition_events(result)
        if overall != "healthy":
            log.warning(  # noqa: F821
                "system_health: periodic check — %s (score %.3f)",
                overall, result.get("score", 0),
            )
    except Exception as exc:
        log.error("system_health: periodic check failed: %s", exc)  # noqa: F821
        _set_result("error", error=str(exc)[:200])
