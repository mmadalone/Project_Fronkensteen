"""Calendar Promotion Engine — Task 18a of Voice Context Architecture.

Promotes Google Calendar events from L3 (API) to L2 (memory) and L1
(input_text helpers) for fast agent access. Fetches a 48-hour window
(today + tomorrow), detects work days from event keywords, and updates
hot-context helpers. Exposes pyscript.calendar_promote_now with a
5-minute promote cache to debounce rapid triggers.
"""
import asyncio
import json
import re
import time
from datetime import datetime, timedelta
from typing import Any

from shared_utils import (
    build_result_entity_name,
    get_person_config,
    get_person_slugs,
    load_entity_config,
    reload_entity_config,
)

# =============================================================================
# Calendar Promotion Engine — Task 18a of Voice Context Architecture
# =============================================================================
# Promotes Google Calendar data from L3 (API) to L2 (memory) for fast agent
# access. Also updates L1 input_text helpers for hot context injection.
#
# Services:
#   pyscript.calendar_promote_now
#     On-demand calendar promotion. Fetches today + tomorrow events from
#     Google Calendar, formats them, writes to L2 memory, updates helpers.
#     Called by automations (midnight sync, state change) and by agents
#     when user asks about schedule.
#
# Key design:
#   - Fetches 48h window (today + tomorrow) in one call per calendar
#   - L2 keys: calendar_today:{person}, calendar_tomorrow:{person}
#   - L1 sensors: sensor.ai_calendar_today_summary, _tomorrow_summary (state.set)
#   - Stale flag: input_boolean.ai_calendar_stale (set on API failure)
#   - Promote cache: 5 min TTL to debounce rapid state-change triggers
#   - Event dedup: memory_set upserts by key — no L2 duplicates
#   - Test mode: mock data from input_text.ai_test_calendar_event
#
# Dependencies:
#   - pyscript/memory.py (L2: memory_set)
#   - pyscript/notification_dedup.py (dedup_announce for reminders)
#   - packages/ai_calendar_promotion.yaml (helpers)
#   - packages/ai_test_harness.yaml (test mode toggle)
#   - packages/ai_predictive_schedule.yaml (input_text.ai_test_calendar_event)
#   - Primary calendar (from entity_config.yaml persons section)
#   - calendar.holidays_in_spain (Spanish holidays)
#   - calendar.birthdays (Google Contacts birthdays)
#
# Deployed: 2026-03-02
# =============================================================================

RESULT_ENTITY = "sensor.ai_calendar_promotion_status"


def _helper_int(entity_id, default):
    try:
        val = state.get(entity_id)  # noqa: F821
        if val and val not in ("unknown", "unavailable", ""):
            return int(float(val))
    except Exception:
        pass
    return default


def _helper_str(entity_id, default):
    try:
        val = state.get(entity_id)  # noqa: F821
        if val and val not in ("unknown", "unavailable", ""):
            return str(val)
    except Exception:
        pass
    return default


def _get_calendar_entities() -> tuple[str, str, str]:
    """Read calendar entities: helper first → entity_config fallback → log error if empty."""
    cfg = load_entity_config()
    cals = cfg.get("calendars", {})
    main = cals.get("main", "") if cals else ""
    holidays = cals.get("holidays", "") if cals else ""
    birthdays = cals.get("birthdays", "") if cals else ""
    if not main and not holidays and not birthdays:
        log.error("cal_promote: no calendar entities in entity_config.yaml")  # noqa: F821
    return (
        main or "",
        holidays or "calendar.holidays_in_spain",
        birthdays or "calendar.birthdays",
    )


# ── Module-Level State ───────────────────────────────────────────────────────

_promote_cache: dict[str, Any] = {}
_calendar_triggers = []        # factory-created trigger references (keep alive)
result_entity_name: dict[str, str] = {}
_consecutive_failures: int = 0


# ── Entity Name Helpers (pattern from notification_dedup.py) ─────────────────

def _ensure_result_entity_name(force: bool = False) -> None:
    global result_entity_name
    if force or not result_entity_name:
        result_entity_name = build_result_entity_name(RESULT_ENTITY)


def _set_result(state_value: str = "ok", **attrs: Any) -> None:
    _ensure_result_entity_name()
    attrs.update(result_entity_name)
    state.set(RESULT_ENTITY, value=state_value, new_attributes=attrs)  # noqa: F821


# ── Test Mode ────────────────────────────────────────────────────────────────

def _check_test_mode() -> bool:
    try:
        return str(state.get("input_boolean.ai_test_mode") or "off").lower() == "on"  # noqa: F821
    except NameError:
        return False


# ── Pure-Python Sync Helpers ─────────────────────────────────────────────────

@pyscript_compile  # noqa: F821
def _format_time_from_iso(iso_str: str) -> str:
    """Extract HH:MM from an ISO datetime string."""
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.strftime("%H:%M")
    except (ValueError, TypeError):
        return ""


@pyscript_compile  # noqa: F821
def _is_all_day_event(event: dict) -> bool:
    """Check if event is all-day (date-only start, no T separator)."""
    start = event.get("start", "")
    if isinstance(start, str):
        return "T" not in start and len(start) <= 10
    return False


@pyscript_compile  # noqa: F821
def _is_multiday_event(event: dict, ref_date_str: str) -> tuple:
    """Check if event spans multiple days.

    Returns (is_multi, day_num, total_days).
    ref_date_str: "YYYY-MM-DD" — the date we're rendering for.
    """
    start = event.get("start", "")
    end = event.get("end", "")

    if not start or not end:
        return (False, 1, 1)

    try:
        start_date = datetime.strptime(start[:10], "%Y-%m-%d").date()
        end_date = datetime.strptime(end[:10], "%Y-%m-%d").date()
        ref_date = datetime.strptime(ref_date_str, "%Y-%m-%d").date()

        # For all-day events, end date is exclusive
        if _is_all_day_event(event):
            total_days = (end_date - start_date).days
        else:
            total_days = (end_date - start_date).days + 1
            if total_days < 1:
                total_days = 1

        if total_days <= 1:
            return (False, 1, 1)

        day_num = (ref_date - start_date).days + 1
        if day_num < 1:
            day_num = 1
        if day_num > total_days:
            day_num = total_days

        return (True, day_num, total_days)
    except (ValueError, TypeError):
        return (False, 1, 1)


@pyscript_compile  # noqa: F821
def _format_event_compact(event: dict, ref_date_str: str) -> str:
    """Format a single event for L2 storage (compact).

    Formats:
    - Timed: "10:00 Dentist"
    - All-day: "All day: Team offsite"
    - Multi-day: "All day: Conference (Day 2/3)"
    """
    summary = event.get("summary", "Untitled")
    is_multi, day_num, total_days = _is_multiday_event(event, ref_date_str)

    if _is_all_day_event(event):
        if is_multi:
            return f"All day: {summary} (Day {day_num}/{total_days})"
        return f"All day: {summary}"

    start_str = _format_time_from_iso(event.get("start", ""))
    if not start_str:
        return summary

    end_str = _format_time_from_iso(event.get("end", ""))
    if end_str and end_str != start_str:
        time_str = f"{start_str}-{end_str}"
    else:
        time_str = start_str

    if is_multi:
        return f"{time_str} {summary} (Day {day_num}/{total_days})"
    return f"{time_str} {summary}"


@pyscript_compile  # noqa: F821
def _format_events_compact(events: list, ref_date_str: str) -> str:
    """Format a list of events for L2 storage. Pipe-delimited."""
    if not events:
        return "No events"

    formatted = []
    for ev in events:
        formatted.append(_format_event_compact(ev, ref_date_str))

    return " | ".join(formatted)


@pyscript_compile  # noqa: F821
def _format_events_for_helper(events: list, ref_date_str: str) -> str:
    """Format events for input_text helper (L1). Same as compact, truncated."""
    text = _format_events_compact(events, ref_date_str)
    if len(text) > 250:
        text = text[:247] + "..."
    return text


@pyscript_compile  # noqa: F821
def _extract_events_for_date(all_events: list, date_str: str) -> list:
    """Filter events that overlap with a specific date.

    An event overlaps if its start date <= date <= end date (exclusive for
    all-day, inclusive for timed).
    """
    if not all_events:
        return []

    try:
        ref_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return []

    matching = []
    for ev in all_events:
        start = ev.get("start", "")
        end = ev.get("end", "")

        if not start:
            continue

        try:
            start_date = datetime.strptime(start[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            continue

        try:
            end_date = datetime.strptime(end[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            end_date = start_date + timedelta(days=1)

        is_all_day = _is_all_day_event(ev)

        if is_all_day:
            # All-day: end is exclusive
            if start_date <= ref_date < end_date:
                matching.append(ev)
        else:
            # Timed: end is inclusive (event active on both start and end day)
            if start_date <= ref_date <= end_date:
                matching.append(ev)

    return matching


@pyscript_compile  # noqa: F821
def _filter_ended_events(events: list, now_iso: str) -> list:
    """Remove timed events whose end time has already passed.

    Prevents cross-midnight events (e.g., 23:56–00:16) from appearing in the
    morning briefing. All-day events are always kept.
    """
    if not events or not now_iso:
        return events

    try:
        now_dt = datetime.fromisoformat(now_iso)
    except (ValueError, TypeError):
        return events

    kept = []
    for ev in events:
        if _is_all_day_event(ev):
            kept.append(ev)
            continue
        end = ev.get("end", "")
        if not end or "T" not in end:
            kept.append(ev)
            continue
        try:
            end_dt = datetime.fromisoformat(end)
            if end_dt >= now_dt:
                kept.append(ev)
        except (ValueError, TypeError):
            kept.append(ev)
    return kept


@pyscript_compile  # noqa: F821
def _sort_events(events: list) -> list:
    """Sort events: timed first (by start time), then all-day."""
    timed = []
    all_day = []

    for ev in events:
        if _is_all_day_event(ev):
            all_day.append(ev)
        else:
            timed.append(ev)

    timed.sort(key=lambda e: e.get("start", ""))
    all_day.sort(key=lambda e: e.get("summary", "").lower())

    return timed + all_day


@pyscript_compile  # noqa: F821
def _parse_mock_events(mock_str: str) -> list:
    """Parse mock calendar event string into event-like dicts.

    Supported formats:
    - Pipe-delimited: "10:00 Dentist | 14:00 Meeting | All day: Holiday"
    - Single: "Team standup at 09:00"
    - JSON list: [{"summary": "...", "start": "...", "end": "..."}]
    """
    if not mock_str or not mock_str.strip():
        return []

    mock_str = mock_str.strip()

    # Try JSON first
    if mock_str.startswith("["):
        try:
            return json.loads(mock_str)
        except (json.JSONDecodeError, TypeError):
            pass

    # Pipe-delimited or single
    if "|" in mock_str:
        parts = [p.strip() for p in mock_str.split("|") if p.strip()]
    else:
        parts = [mock_str.strip()]

    events = []
    today_str = datetime.now().strftime("%Y-%m-%d")
    tomorrow_str = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

    for part in parts:
        # "All day: Holiday"
        if part.lower().startswith("all day:"):
            summary = part[8:].strip()
            events.append({
                "summary": summary,
                "start": today_str,
                "end": (datetime.strptime(today_str, "%Y-%m-%d")
                        + timedelta(days=2)).strftime("%Y-%m-%d"),
            })
            continue

        # "10:00 Dentist" (HH:MM prefix)
        time_match = re.match(r"^(\d{1,2}:\d{2})\s+(.+)$", part)
        if time_match:
            t, summary = time_match.group(1), time_match.group(2)
            # Create for both today and tomorrow (test both paths)
            events.append({
                "summary": summary,
                "start": f"{today_str}T{t}:00",
                "end": f"{today_str}T{t}:00",
            })
            events.append({
                "summary": summary,
                "start": f"{tomorrow_str}T{t}:00",
                "end": f"{tomorrow_str}T{t}:00",
            })
            continue

        # "Dentist at 10:00"
        at_match = re.match(r"^(.+?)\s+at\s+(\d{1,2}:\d{2})$", part,
                            re.IGNORECASE)
        if at_match:
            summary, t = at_match.group(1), at_match.group(2)
            events.append({
                "summary": summary,
                "start": f"{today_str}T{t}:00",
                "end": f"{today_str}T{t}:00",
            })
            events.append({
                "summary": summary,
                "start": f"{tomorrow_str}T{t}:00",
                "end": f"{tomorrow_str}T{t}:00",
            })
            continue

        # Fallback: all-day event with just a title
        events.append({
            "summary": part,
            "start": today_str,
            "end": (datetime.strptime(today_str, "%Y-%m-%d")
                    + timedelta(days=2)).strftime("%Y-%m-%d"),
        })

    return events


# ── L2 Memory Helper ────────────────────────────────────────────────────────

async def _l2_set(
    key: str, value: str, tags: str,
    scope: str = "user", expiration_days: int = 1, owner: str = "",
) -> bool:
    """Write entry to L2 via memory_set. Returns True on success.

    owner: slug of the person the row is about (the slug in its key).
    "" lets memory_set resolve the owner, as before.
    """
    try:
        result = pyscript.memory_set(  # noqa: F821
            key=key, value=value, scope=scope,
            expiration_days=expiration_days,
            tags=tags, force_new=True, owner=owner,
        )
        resp = await result
        return resp is not None and resp.get("status") == "ok"
    except Exception as exc:
        log.warning(f"cal_promote: L2 set failed key={key}: {exc}")  # noqa: F821
        return False


# ── Calendar Fetch ───────────────────────────────────────────────────────────

async def _fetch_calendar_events(
    entity_id: str, start_str: str, end_str: str,
) -> list | None:
    """Fetch events from a HA calendar entity.

    Returns list of event dicts on success, None on API failure.
    None vs [] distinction: None = API error (set stale flag),
    [] = API success but no events.
    """
    try:
        result = calendar.get_events(  # noqa: F821
            entity_id=entity_id,
            start_date_time=start_str,
            end_date_time=end_str,
        )
        resp = await result

        events = []
        if isinstance(resp, dict):
            # Standard format: {entity_id: {events: [...]}}
            for key in resp:
                val = resp[key]
                if isinstance(val, dict) and "events" in val:
                    events = val["events"]
                    break
            # Alternate format: {events: [...]}
            if not events and "events" in resp:
                events = resp["events"]
        elif isinstance(resp, list):
            events = resp

        return events
    except Exception as exc:
        log.warning(  # noqa: F821
            f"cal_promote: fetch failed {entity_id}: {exc}"
        )
        return None


# ── HA Helper Updates ────────────────────────────────────────────────────────

async def _update_helper(entity_id: str, value: str) -> None:
    """Update an input_text helper, truncating to 255 chars."""
    try:
        await service.call(  # noqa: F821
            "input_text", "set_value",
            entity_id=entity_id, value=str(value)[:255],
        )
    except Exception as exc:
        log.warning(  # noqa: F821
            f"cal_promote: helper update failed {entity_id}: {exc}"
        )


def _set_stale_flag(stale: bool) -> None:
    """Set or clear the calendar stale flag."""
    try:
        state.set(  # noqa: F821
            "sensor.ai_calendar_stale", "on" if stale else "off",
            new_attributes={
                "icon": "mdi:calendar-alert",
                "friendly_name": "AI Calendar Data Stale",
            },
        )
    except Exception as exc:
        log.warning(f"cal_promote: stale flag failed: {exc}")  # noqa: F821


def _update_last_sync() -> None:
    """Update last sync timestamp."""
    try:
        now_iso = datetime.now().isoformat(timespec="seconds")
        state.set(  # noqa: F821
            "sensor.ai_calendar_last_sync", now_iso,
            new_attributes={
                "icon": "mdi:calendar-clock",
                "friendly_name": "AI Calendar Last Sync",
            },
        )
    except Exception as exc:
        log.warning(f"cal_promote: last sync failed: {exc}")  # noqa: F821


# ── I-27: Workday Detection ──────────────────────────────────────────────────

def _detect_work_day(events: list, keywords: list) -> bool:
    """Check if any event summary contains a work-related keyword (case-insensitive)."""
    for event in events:
        summary = (event.get("summary") or "").lower()
        for kw in keywords:
            if kw in summary:
                return True
    return False


# ── Core Promotion Logic ─────────────────────────────────────────────────────

async def _promote_internal(test_mode: bool, force: bool) -> dict:
    """Core promotion logic.

    Fetches 48h window, splits into today/tomorrow, formats, writes L2 + L1.
    Returns result dict.
    """
    global _promote_cache, _consecutive_failures

    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    tomorrow = now.date() + timedelta(days=1)
    tomorrow_str = tomorrow.strftime("%Y-%m-%d")

    # ── Cache check (debounce rapid triggers) ──
    cache_ttl = _helper_int("input_number.ai_calendar_promote_ttl", 300)
    if (not force
            and not test_mode
            and _promote_cache.get("date") == today_str
            and (time.time() - _promote_cache.get("fetched_at", 0))
                < cache_ttl):
        return {
            "status": "ok", "op": "promote",
            "skipped": True, "reason": "cache_valid",
        }

    # ── Kill switch ──
    try:
        enabled = str(
            state.get("input_boolean.ai_calendar_promotion_enabled")  # noqa: F821
            or "on"
        ).lower()
    except NameError:
        enabled = "on"

    if enabled == "off" and not force:
        return {
            "status": "ok", "op": "promote",
            "skipped": True, "reason": "disabled",
        }

    # ── Fetch events ──
    all_main_events = None
    all_holiday_events = None
    all_birthday_events = None
    api_failed = False

    if test_mode:
        try:
            mock = str(
                state.get("input_text.ai_test_calendar_event") or ""  # noqa: F821
            )
        except NameError:
            mock = ""

        if mock:
            all_main_events = _parse_mock_events(mock)
            log.info(  # noqa: F821
                f"cal_promote [TEST]: parsed {len(all_main_events)} mock events"
            )
        else:
            all_main_events = []
            log.info("cal_promote [TEST]: no mock events configured")  # noqa: F821

        all_holiday_events = []
        all_birthday_events = []
    else:
        # Real calendar queries — 48h window
        start_dt = f"{today_str}T00:00:00"
        end_dt = f"{tomorrow_str}T23:59:59"

        cal_main, cal_holidays, cal_birthdays = _get_calendar_entities()

        all_main_events = await _fetch_calendar_events(
            cal_main, start_dt, end_dt,
        )
        all_holiday_events = await _fetch_calendar_events(
            cal_holidays, start_dt, end_dt,
        )
        all_birthday_events = await _fetch_calendar_events(
            cal_birthdays, start_dt, end_dt,
        )

        if all_main_events is None:
            api_failed = True
            all_main_events = []
        if all_holiday_events is None:
            all_holiday_events = []
        if all_birthday_events is None:
            all_birthday_events = []

    # ── Handle API failure ──
    if api_failed and not test_mode:
        _consecutive_failures += 1
        _set_stale_flag(True)
        log.warning(  # noqa: F821
            "cal_promote: main calendar API failed — stale flag set, "
            f"preserving existing L2 data (failures={_consecutive_failures})"
        )
        # ── T24-3b: Persistent notification after repeated failures ──
        failure_threshold = _helper_int("input_number.ai_calendar_failure_threshold", 3)
        if _consecutive_failures >= failure_threshold:
            try:
                await service.call(  # noqa: F821
                    "persistent_notification", "create",
                    title="Calendar Integration: Repeated Failures",
                    message=(
                        f"Google Calendar API has failed {_consecutive_failures} "
                        f"consecutive times. Check Google auth and calendar "
                        f"integration in Settings → Integrations."
                    ),
                    notification_id="ai_calendar_api_failure",
                )
            except Exception:
                pass
        return {
            "status": "ok", "op": "promote",
            "api_failed": True, "stale": True,
            "consecutive_failures": _consecutive_failures,
        }

    # ── T24-3b: Reset failure counter on success ──
    if _consecutive_failures > 0:
        _consecutive_failures = 0
        try:
            await service.call(  # noqa: F821
                "persistent_notification", "dismiss",
                notification_id="ai_calendar_api_failure",
            )
        except Exception:
            pass

    # ── Merge all event sources ──
    all_events = list(all_main_events)

    for ev in all_holiday_events:
        all_events.append(ev)

    for ev in all_birthday_events:
        all_events.append(ev)

    # ── Split by day ──
    today_events = _sort_events(
        _extract_events_for_date(all_events, today_str)
    )
    tomorrow_events = _sort_events(
        _extract_events_for_date(all_events, tomorrow_str)
    )

    # ── Filter out ended timed events for today (I-26: cross-midnight fix) ──
    # A 23:56–00:16 event should not appear at 08:00.
    now_iso = now.isoformat()
    today_events = _filter_ended_events(today_events, now_iso)

    # ── Format ──
    today_compact = _format_events_compact(today_events, today_str)
    tomorrow_compact = _format_events_compact(tomorrow_events, tomorrow_str)
    today_helper = _format_events_for_helper(today_events, today_str)
    tomorrow_helper = _format_events_for_helper(tomorrow_events, tomorrow_str)

    l2_today_ok = False
    l2_tomorrow_ok = False

    if test_mode:
        log.info(  # noqa: F821
            f"cal_promote [TEST]: today ({len(today_events)} events): "
            f"{today_compact}"
        )
        log.info(  # noqa: F821
            f"cal_promote [TEST]: tomorrow ({len(tomorrow_events)} events): "
            f"{tomorrow_compact}"
        )
        slugs = get_person_slugs()
        log.info(  # noqa: F821
            "cal_promote [TEST]: WOULD write L2 keys for persons: %s",
            slugs,
        )
        l2_today_ok = True
        l2_tomorrow_ok = True
    else:
        # ── Write to L2 per-person (Task 22) ──
        # For now, all persons share the same household calendar data.
        # Per-person calendar filtering uses get_person_config(slug, "calendar").
        for slug in get_person_slugs():
            person_cal = get_person_config(slug, "calendar", "")
            # Skip persons with no calendar configured (they share household data)
            cal_tag = f"calendar {slug} schedule"
            await _l2_set(
                key=f"calendar_today:{slug}",
                value=today_compact,
                tags=f"{cal_tag} today",
                scope="user",
                expiration_days=1,
                owner=slug,
            )
            await _l2_set(
                key=f"calendar_tomorrow:{slug}",
                value=tomorrow_compact,
                tags=f"{cal_tag} tomorrow",
                scope="user",
                expiration_days=2,
                owner=slug,
            )
        l2_today_ok = True
        l2_tomorrow_ok = True

        # ── Update L1 sensors (shared household summary) ──
        state.set(  # noqa: F821
            "sensor.ai_calendar_today_summary",
            str(today_helper)[:255],
            new_attributes={
                "icon": "mdi:calendar-today",
                "friendly_name": "AI Calendar Today Summary",
            },
        )
        state.set(  # noqa: F821
            "sensor.ai_calendar_tomorrow_summary",
            str(tomorrow_helper)[:255],
            new_attributes={
                "icon": "mdi:calendar-arrow-right",
                "friendly_name": "AI Calendar Tomorrow Summary",
            },
        )

        # ── Per-person L1 helpers (Gap 1: identity-aware hot context) ──
        for slug in get_person_slugs():
            await _update_helper(
                f"input_text.ai_calendar_today_summary_{slug}", today_helper,
            )
            await _update_helper(
                f"input_text.ai_calendar_tomorrow_summary_{slug}", tomorrow_helper,
            )

        _update_last_sync()
        _set_stale_flag(False)

        # ── I-27: Auto-detect work day from calendar keywords ──
        try:
            override_on = state.get(  # noqa: F821
                "input_boolean.ai_work_day_manual_override"
            )
            if override_on != "on":
                keywords_csv = state.get(  # noqa: F821
                    "input_text.ai_work_calendar_keywords"
                ) or "standup,sprint,meeting,client,1:1,work,office,scrum,daily"
                keywords = [
                    k.strip().lower() for k in keywords_csv.split(",")
                    if k.strip()
                ]
                is_work = _detect_work_day(today_events, keywords)
                target_val = "on" if is_work else "off"
                # Update shared household helper
                current = state.get(  # noqa: F821
                    "sensor.ai_context_work_day"
                )
                if current != target_val:
                    state.set(  # noqa: F821
                        "sensor.ai_context_work_day", target_val,
                        new_attributes={
                            "icon": "mdi:briefcase",
                            "friendly_name": "AI Context Work Day",
                        },
                    )
                    log.info(  # noqa: F821
                        f"cal_promote: auto-set work_day={is_work} "
                        f"(matched keywords in today events)"
                    )
                # Update per-person work day helpers (Task 22)
                for slug in get_person_slugs():
                    eid = f"input_boolean.ai_context_work_day_{slug}"
                    try:
                        if state.get(eid) != target_val:  # noqa: F821
                            await service.call(  # noqa: F821
                                "input_boolean",
                                "turn_on" if is_work else "turn_off",
                                entity_id=eid,
                            )
                    except Exception:
                        pass  # helper may not exist for all persons
        except Exception as exc:
            log.warning(f"cal_promote: work day detection failed: {exc}")  # noqa: F821

        # ── I-29: Auto-detect work day for TOMORROW ──
        try:
            if override_on != "on":
                is_work_tomorrow = _detect_work_day(tomorrow_events, keywords)
                target_tmrw = "on" if is_work_tomorrow else "off"
                current_tmrw = state.get(  # noqa: F821
                    "sensor.ai_context_work_day_tomorrow"
                )
                if current_tmrw != target_tmrw:
                    state.set(  # noqa: F821
                        "sensor.ai_context_work_day_tomorrow", target_tmrw,
                        new_attributes={
                            "icon": "mdi:briefcase-clock",
                            "friendly_name": "AI Context Work Day Tomorrow",
                        },
                    )
                    log.info(  # noqa: F821
                        f"cal_promote: auto-set work_day_tomorrow="
                        f"{is_work_tomorrow}"
                    )
        except Exception as exc:
            log.warning(  # noqa: F821
                f"cal_promote: tomorrow work day detection failed: {exc}"
            )

    # ── Update cache ──
    _promote_cache = {
        "date": today_str,
        "fetched_at": time.time(),
    }

    return {
        "status": "ok",
        "op": "promote",
        "today_events": len(today_events),
        "tomorrow_events": len(tomorrow_events),
        "today_summary": today_compact,
        "tomorrow_summary": tomorrow_compact,
        "l2_today": l2_today_ok,
        "l2_tomorrow": l2_tomorrow_ok,
        "api_failed": False,
        "stale": False,
        "test_mode": test_mode,
    }


# ── C8: Calendar Event Creation ──────────────────────────────────────────────

@pyscript_compile  # noqa: F821
def _validate_event_params(
    summary: str,
    start_date_time: str,
    end_date_time: str,
    start_date: str,
    default_duration_min: int,
) -> dict:
    """Validate and normalise calendar event parameters.

    Returns {"valid": True, ...params} or {"valid": False, "error": "..."}.
    """
    if not summary or not summary.strip():
        return {"valid": False, "error": "Event summary is required"}

    summary = summary.strip()
    start_date_time = (start_date_time or "").strip()
    end_date_time = (end_date_time or "").strip()
    start_date = (start_date or "").strip()

    if not start_date_time and not start_date:
        return {
            "valid": False,
            "error": "Either start_date_time or start_date is required",
        }

    now = datetime.now()
    today = now.date()

    if start_date and not start_date_time:
        # ── All-day event ──
        try:
            sd = datetime.strptime(start_date, "%Y-%m-%d").date()
        except ValueError:
            return {
                "valid": False,
                "error": f"Invalid start_date format: {start_date} "
                         f"(expected YYYY-MM-DD)",
            }

        if sd < today:
            return {
                "valid": False,
                "error": f"Start date {start_date} is in the past",
            }

        # HA requires end_date for all-day events (exclusive)
        ed = sd + timedelta(days=1)

        return {
            "valid": True,
            "is_all_day": True,
            "summary": summary,
            "start_date": sd.strftime("%Y-%m-%d"),
            "end_date": ed.strftime("%Y-%m-%d"),
        }

    # ── Timed event ──
    try:
        sdt = datetime.strptime(start_date_time, "%Y-%m-%d %H:%M")
    except ValueError:
        return {
            "valid": False,
            "error": f"Invalid start_date_time format: {start_date_time} "
                     f"(expected YYYY-MM-DD HH:MM)",
        }

    if sdt.date() < today:
        return {
            "valid": False,
            "error": f"Start date/time {start_date_time} is in the past",
        }

    if end_date_time:
        try:
            edt = datetime.strptime(end_date_time, "%Y-%m-%d %H:%M")
        except ValueError:
            return {
                "valid": False,
                "error": f"Invalid end_date_time format: {end_date_time} "
                         f"(expected YYYY-MM-DD HH:MM)",
            }
    else:
        edt = sdt + timedelta(minutes=default_duration_min)

    return {
        "valid": True,
        "is_all_day": False,
        "summary": summary,
        "start_date_time": sdt.strftime("%Y-%m-%d %H:%M:%S"),
        "end_date_time": edt.strftime("%Y-%m-%d %H:%M:%S"),
    }


@service(supports_response="only")  # noqa: F821
async def calendar_create_event(
    summary: str,
    start_date_time: str = "",
    end_date_time: str = "",
    start_date: str = "",
    description: str = "",
    location: str = "",
    calendar_entity: str = "",
):
    """
    yaml
    name: Calendar Create Event
    description: >-
      Create a new Google Calendar event. Validates parameters, creates the
      event via calendar.create_event, and refreshes L2/L1 data. Returns
      status dict with event details or error message.
    fields:
      summary:
        name: Summary
        description: Event title/summary (required).
        required: true
        selector:
          text: {}
      start_date_time:
        name: Start Date/Time
        description: "Timed event start: YYYY-MM-DD HH:MM (24h local time)."
        selector:
          text: {}
      end_date_time:
        name: End Date/Time
        description: "Timed event end: YYYY-MM-DD HH:MM (optional — default duration applied)."
        selector:
          text: {}
      start_date:
        name: Start Date
        description: "All-day event date: YYYY-MM-DD."
        selector:
          text: {}
      description:
        name: Description
        description: "Event description or notes (optional)."
        selector:
          text:
            multiline: true
      location:
        name: Location
        description: "Event location (optional)."
        selector:
          text: {}
      calendar_entity:
        name: Calendar Entity
        description: "Calendar entity to create event on. Empty = default main calendar."
        selector:
          entity:
            domain: calendar
    """
    t_start = time.monotonic()

    # Service arguments can arrive as numbers (a title like "1984") or None.
    summary = _txt(summary)
    start_date_time = _txt(start_date_time)
    end_date_time = _txt(end_date_time)
    start_date = _txt(start_date)
    description = _txt(description)
    location = _txt(location)
    calendar_entity = _txt(calendar_entity)

    # ── Resolve calendar entity ──
    cal_entity = (calendar_entity or "").strip()
    if not cal_entity:
        cal_entity = _get_calendar_entities()[0]
    if _calendar_down(cal_entity):
        error_result = _down_error("create")
        error_result["error"] = (
            "The calendar can't be reached right now (its last sync failed). Try again "
            "in a few minutes. Nothing was created."
        )
        error_result["elapsed_ms"] = round((time.monotonic() - t_start) * 1000, 1)
        _set_result("error", **error_result)
        return error_result

    # ── Read default duration ──
    default_dur = _helper_int(
        "input_number.ai_calendar_default_event_duration", 60,
    )

    # ── Validate parameters ──
    params = _validate_event_params(
        summary=summary,
        start_date_time=start_date_time,
        end_date_time=end_date_time,
        start_date=start_date,
        default_duration_min=default_dur,
    )

    if not params.get("valid"):
        elapsed = round((time.monotonic() - t_start) * 1000, 1)
        error_result = {
            "status": "error",
            "op": "create",
            "error": params.get("error", "Validation failed"),
            "elapsed_ms": elapsed,
        }
        _set_result("error", **error_result)
        return error_result

    # ── Create event via HA service ──
    try:
        svc_data = {
            "entity_id": cal_entity,
            "summary": params["summary"],
        }

        if (description or "").strip():
            svc_data["description"] = description.strip()
        if (location or "").strip():
            svc_data["location"] = location.strip()

        if params["is_all_day"]:
            svc_data["start_date"] = params["start_date"]
            svc_data["end_date"] = params["end_date"]
        else:
            svc_data["start_date_time"] = params["start_date_time"]
            svc_data["end_date_time"] = params["end_date_time"]

        # blocking=True: wait for the calendar, so a refused create is reported
        # as an error instead of "ok" (pyscript would otherwise fire it and go on).
        # The day is read before and after: an unavailable calendar drops a
        # create without any error, and "ok" must mean the event is there.
        new_day = _copy_day(svc_data)
        before, before_err = await _day_events(cal_entity, new_day)
        before_keys = [_ev_key(e) for e in before]
        calendar.create_event(blocking=True, **svc_data)  # noqa: F821

    except Exception as exc:
        elapsed = round((time.monotonic() - t_start) * 1000, 1)
        error_result = {
            "status": "error",
            "op": "create",
            "error": str(exc),
            "elapsed_ms": elapsed,
        }
        log.error(f"cal_create: failed: {exc}")  # noqa: F821
        _set_result("error", **error_result)
        return error_result

    new_uid = ""
    several = False
    if not before_err:
        after, after_err = await _day_events(cal_entity, new_day)
        made, several = (None, False) if after_err else _pick_copy(after, before_keys, svc_data)
        if not after_err and made is None:
            error_result = {
                "status": "error",
                "op": "create",
                "error": (
                    "The calendar didn't show the new event (it may not be reachable right "
                    "now), so it may not have been created. Check the calendar before trying again."
                ),
                "elapsed_ms": round((time.monotonic() - t_start) * 1000, 1),
            }
            log.error(f"cal_create: '{params['summary']}' is not on the calendar after the create")  # noqa: F821
            _set_result("error", **error_result)
            return error_result
        if made is not None and not several:
            new_uid = made.get("uid") or ""

    # ── Post-creation: refresh L2/L1 ──
    try:
        await _promote_internal(False, True)
    except Exception as exc:
        log.warning(  # noqa: F821
            f"cal_create: post-creation promote failed: {exc}"
        )

    elapsed = round((time.monotonic() - t_start) * 1000, 1)
    start_field = (
        params.get("start_date", "")
        if params["is_all_day"]
        else params.get("start_date_time", "")
    )
    end_field = (
        params.get("end_date", "")
        if params["is_all_day"]
        else params.get("end_date_time", "")
    )

    ok_result = {
        "status": "ok",
        "op": "create",
        "summary": params["summary"],
        "start": start_field,
        "end": end_field,
        "is_all_day": params["is_all_day"],
        "uid": new_uid,
        "calendar": cal_entity,
        "elapsed_ms": elapsed,
    }
    if several:
        ok_result["note"] = (
            f"The calendar shows more than one '{params['summary']}' at that time, so no "
            "uid is given: search by title and date before acting on it."
        )

    log.info(  # noqa: F821
        f"cal_create: created '{params['summary']}' "
        f"start={start_field} end={end_field} "
        f"all_day={params['is_all_day']} cal={cal_entity} {elapsed}ms"
    )
    _set_result("ok", **ok_result)
    return ok_result


# ── C8b: Calendar Find / Delete / Edit ──────────────────────────────────────
#
# Safety rules (2026-11-05):
# - Every occurrence of a repeating event shares one uid. A delete with a uid
#   and no recurrence_id removes the WHOLE series on Google, so one-occurrence
#   deletes and edits always need the occurrence's recurrence_id, and anything
#   that repeats without one is refused (unless the whole series is the target).
#   That needs calendar_utils to return recurrence_id/rrule (local patch); if it
#   doesn't, delete/edit refuse everything except an explicit whole-series delete.
# - Writes wait for the calendar (blocking=True). Without it pyscript fires the
#   service in the background and a failure is never seen here. (pyscript awaits
#   a service call where it is written, so it can't be wrapped in asyncio.wait_for.)
# - An edit saves the new version first and removes the original second, so a
#   failed save never loses the event. (A retried half-finished edit can leave a
#   duplicate, never a loss: copies are not "reused", because a same-title twin
#   at the same time is indistinguishable from a leftover copy.)
# - After a delete, the uid is looked up again; if anything other than what was
#   asked disappeared (or stayed), the result says so instead of "ok".
# - An event found by title + date is authoritative: a recurrence_id that names a
#   different occurrence is never used in its place. A uid is checked against the
#   title and date sent with it, on the occurrence about to be acted on: whole
#   words (plus simple word endings) only; an abbreviation or extra words count
#   only when no other event matches them.
# - An edit or create is confirmed by reading the calendar back before anything
#   is deleted or 'ok' is said (a calendar that is unavailable drops the create
#   silently); an unavailable calendar is refused up front.
# - Acting by title (no uid) needs the title as whole words; a match inside a
#   word ('spa' in 'Spanish class') is offered for confirmation instead.
# - A whole-series (or from-here-on) delete aimed at an occurrence renamed in the
#   calendar app asks first: the series carries another title.
# - Voice edits can add to a description (add_to_description) but never remove
#   or reword existing text; new_description must keep the current text.
# - Lists of more than 5 events carry no descriptions: new_description replaces
#   the whole text, so the agent must only ever see a description in full.

_WIDE_BACK_DAYS = 30
_WIDE_AHEAD_DAYS = 400
_LIST_LIMIT = 10      # occurrences offered in a "which one?" answer
_AGENT_LIMIT = 40     # events returned to the agent by find
_NEARBY_BACK_DAYS = 3  # an "approximate" date may be a few days after the event
_SERIES_AHEAD_DAYS = 1500  # how far a yearly series is read to learn its own title


@pyscript_compile  # noqa: F821
def _match_events(events: list, summary_query: str, target_date: str = "") -> list:
    """Match events by summary substring (case- and accent-insensitive) and, when target_date
    (YYYY-MM-DD) is set, keep only events that cover that day.

    An empty query matches every title; the date filter still applies, so
    "what's on Friday?" lists Friday. Returns the matching event dicts
    (uid, recurrence_id, summary, start, end, etc.).
    """
    from datetime import date, timedelta

    def _covers(ev, day_str):
        # Read dates in the event's own wall time. All-day events end on an
        # exclusive date; a timed event that ends exactly at 00:00 does not
        # cover that day. A date that can't be read never matches.
        start = ev.get("start") or ""
        end = ev.get("end") or ""
        try:
            day = date.fromisoformat(day_str)
            s_day = date.fromisoformat(start[:10])
        except ValueError:
            return False
        try:
            e_day = date.fromisoformat(end[:10]) if end else None
        except ValueError:
            e_day = None
        if e_day is None:
            return s_day == day
        if len(end) <= 10:
            return s_day <= day < max(e_day, s_day + timedelta(days=1))
        if end[11:19] == "00:00:00" and e_day > s_day:
            e_day = e_day - timedelta(days=1)
        return s_day <= day <= e_day

    if not events:
        return []

    import unicodedata

    def _fold(text):
        text = unicodedata.normalize("NFKD", "" if text is None else str(text))
        text = "".join([c for c in text if not unicodedata.combining(c)])
        return " ".join(text.lower().split())

    query = _fold(summary_query)
    matched = []
    for ev in events:
        if query and query not in _fold(ev.get("summary")):
            continue
        if target_date and not _covers(ev, target_date):
            continue
        matched.append(ev)

    return matched


@pyscript_compile  # noqa: F821
def _brief(events: list, limit: int = 10) -> list:
    """The fields an agent needs to name or pick an event. Descriptions are left
    out: a shortened copy sent back as new_description would cut the original."""
    keep = ("summary", "start", "end", "location", "uid", "recurrence_id")
    out = []
    for ev in events[:limit]:
        out.append({k: ev.get(k) for k in keep if ev.get(k) not in (None, "")})
    return out


@pyscript_compile  # noqa: F821
def _occ_key(ev: dict) -> tuple:
    """Identity of one event/occurrence within a uid."""
    return (ev.get("recurrence_id") or "", ev.get("start") or "")


@pyscript_compile  # noqa: F821
def _starts_at_or_after(ev: dict, ref: dict) -> bool:
    """True if ev starts at or after ref (two occurrences of one series)."""
    from datetime import datetime

    a = ev.get("start") or ""
    b = ref.get("start") or ""
    if len(a) <= 10 or len(b) <= 10:
        return a[:10] >= b[:10]
    try:
        return datetime.fromisoformat(a) >= datetime.fromisoformat(b)
    except ValueError:
        return a >= b


@pyscript_compile  # noqa: F821
def _norm_date(value) -> str:
    """'YYYY-MM-DD' (zero-padded) for a date string; '' when empty; None if invalid."""
    from datetime import datetime

    text = ("" if value is None else str(value)).strip()
    if not text:
        return ""
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


@pyscript_compile  # noqa: F821
def _parse_when(value):
    """'YYYY-MM-DD HH:MM' (seconds, 'T' or an offset are fine) -> naive LOCAL
    datetime. A bare date, or anything unparseable, gives None."""
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    text = ("" if value is None else str(value)).strip()
    if len(text) < 16:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace(" ", "T", 1))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = dt_util.as_local(parsed).replace(tzinfo=None)
    return parsed


@pyscript_compile  # noqa: F821
def _offer_order(occ: list, near_date: str = "") -> list:
    """Occurrences in the order to offer them: nearest to near_date when given,
    otherwise upcoming first (soonest first), then past (latest first)."""
    from datetime import date

    def _day(ev):
        try:
            return date.fromisoformat((ev.get("start") or "")[:10])
        except ValueError:
            return None

    if near_date:
        try:
            ref = date.fromisoformat(near_date)
        except ValueError:
            ref = None
        if ref is not None:
            return sorted(occ, key=lambda ev: abs((_day(ev) - ref).days) if _day(ev) else 10 ** 6)
    today = date.today()
    upcoming = sorted([e for e in occ if _day(e) and _day(e) >= today], key=lambda e: e.get("start") or "")
    past = sorted([e for e in occ if not (_day(e) and _day(e) >= today)], key=lambda e: e.get("start") or "", reverse=True)
    return upcoming + past


@pyscript_compile  # noqa: F821
def _by_start(events: list) -> list:
    """Events sorted by start (native sort: pyscript lambdas can't be keys)."""
    return sorted(events, key=lambda ev: ev.get("start") or "")


@pyscript_compile  # noqa: F821
def _title_fit(said, title, mode="normal") -> dict:
    """How the title the agent sent fits an event's title. Case, accents,
    punctuation, a possessive 's and filler words (the, my, with, el, la, en ...)
    are ignored.

    Direction words: 'from' / 'desde' always count. A destination or genitive word
    (to, a, de, del, para ...) the title doesn't have may be left out only when the
    rest is exactly the title's words: 'cumpleaños de Daniel' = 'Cumpleaños
    Daniel' and 'flight to Paris' = 'Flight Paris', but 'tren a Valencia' is not
    'Tren Valencia-Barcelona' and 'flight from Paris' is not 'Flight Paris'.
    When both have direction words, the place after each direction word sent must
    follow the same word in the title ('from Madrid' is not 'from Valencia to
    Madrid'), and a route written with a dash or arrow keeps its order
    ('Barcelona a Valencia' is not 'Tren Valencia-Barcelona'): otherwise 'none'.
    mode 'lenient' always leaves out a destination or genitive word the title
    doesn't have (only used to spot rivals and partial matches, never to act);
    mode 'strict' never leaves one out.

    level 3, kind 'full':    every word sent is in the title, exactly.
    level 2, kind 'ending':  the same, but a word differs by an ending (a plural, a
                             verb form, or another name: 'swimming' / 'Swim',
                             'Marco' / 'Marcos', 'Daniel' / 'Daniela').
    level 2, kind 'abbrev':  the same, but a word sent of 5+ letters only starts a
                             title word ('physio' / 'Physiotherapy').
    level 2, kind 'reverse': every title word is in what was sent, which has more
                             words ('Gym' / 'gym with Ana' -> extra ['ana']);
                             'loose' when a title word matched only by an ending
                             ('cita del dentista' / 'Dentist').
    level 0, kind 'none':    anything else.
    Only a full fit is acted on directly; level 2 needs no better event around.
    Text without word characters (an emoji) fits only a title that contains it.
    """
    import re
    import unicodedata

    filler = {
        "the", "an", "my", "our", "your", "his", "her", "their", "with", "and", "of",
        "at", "in", "on", "for", "el", "la", "los", "las", "un", "una", "unos", "unas",
        "mi", "mis", "tu", "tus", "su", "sus", "con", "y", "e", "amb", "i", "els",
        "les", "meu", "meva", "lo", "en", "na", "l", "d", "n",
    }
    origin = {"from", "desde"}
    dest = {
        "to", "a", "de", "del", "al", "para", "por", "hacia", "into", "towards", "cap",
        "fins", "per",
    }
    direction = origin | dest
    endings = ("s", "es", "ing", "ings", "ed", "a", "as", "o", "os", "er", "ers", "e")

    def _fold(text):
        text = unicodedata.normalize("NFKD", "" if text is None else str(text))
        text = "".join([c for c in text if not unicodedata.combining(c)])
        return " ".join(text.lower().split())

    def _words(text):
        text = re.sub(r"['’]s\b", "", _fold(text))
        return [w for w in re.split(r"[\W_]+", text) if w]

    def _ending(x, y):
        short, long_ = (x, y) if len(x) < len(y) else (y, x)
        if len(short) < 3 or not long_.startswith(short):
            return False
        rest = long_[len(short):]
        if len(rest) >= 2 and rest[0] == short[-1] and rest[1:] in endings:
            rest = rest[1:]  # a doubled final consonant: swim-ming, run-ning
        return rest in endings

    def _best(w, ws, prefix=False):
        if w in ws:
            return "exact"
        if [x for x in ws if _ending(w, x)]:
            return "ending"
        if prefix and len(w) >= 5 and [x for x in ws if x.startswith(w)]:
            return "prefix"
        return None

    def _places_follow(a, b):
        # every 'direction word + next word' sent appears in the title in that order
        for i, w in enumerate(a):
            if w in direction and i + 1 < len(a):
                nxt = a[i + 1]
                if not [
                    j for j in range(len(b) - 1)
                    if b[j] == w and (b[j + 1] == nxt or _ending(b[j + 1], nxt))
                ]:
                    return False
        return True

    def _dedup(ws):
        out = []
        for w in ws:
            if w not in out:
                out.append(w)
        return out

    none = {"level": 0, "kind": "none", "extra": [], "loose": False}
    raw = "" if said is None else str(said)
    if not raw.strip():
        return {"level": 3, "kind": "full", "extra": [], "loose": False}
    a_all = _words(raw)
    if not a_all:
        hit = bool(_fold(raw)) and _fold(raw) in _fold(title)
        return {"level": 3 if hit else 0, "kind": "full" if hit else "none", "extra": [], "loose": False}
    b_all = _words(title)
    if not b_all:
        return none
    # A route written 'X-Y' / 'X → Y' keeps its order: a trip request naming both
    # places the other way round is the other trip. Only for a request with a
    # trip word: in 'Mamá - dentista' / 'el dentista de mamá' the dash is a separator.
    trip = {"to", "from", "a", "al", "desde", "hacia", "hasta", "into", "towards", "cap", "fins"}
    for m in ([] if not [w for w in a_all if w in trip] else re.finditer(r"([^\W_]+)\s*(?:->|[-\u2013\u2014\u2192>])\s*([^\W_]+)", _fold(title))):
        x, y = m.group(1), m.group(2)
        if x in a_all and y in a_all:
            # Which way the request goes: 'a Madrid de Londres' / 'to Madrid from
            # London' start in London even though Madrid is said first.
            ix, iy = a_all.index(x), a_all.index(y)
            # the word before each place, skipping 'the' / 'el' / 'la' ...
            bx = ([w for w in a_all[:ix] if w not in filler] or [""])[-1]
            by = ([w for w in a_all[:iy] if w not in filler] or [""])[-1]
            goes_to = {"to", "a", "al", "hacia", "hasta", "into", "towards", "cap", "fins", "para", "per"}
            comes_from = {"from", "desde", "de", "del"}
            if (bx in goes_to and by in goes_to) or (bx in comes_from and by in comes_from):
                # The same kind of word before both places ('llevar a mamá al dentista':
                # a personal 'a'): they don't tell the way, so keep the order said.
                backwards = ix > iy
            elif bx in goes_to or by in comes_from:
                backwards = True
            elif bx in comes_from or by in goes_to:
                backwards = False
            else:
                backwards = ix > iy
            if backwards:
                return none
    a = [w for w in a_all if w not in filler] or a_all
    b = [w for w in b_all if w not in filler] or b_all
    title_dirs = [w for w in b if w in direction]
    if mode != "strict" and not title_dirs:
        a_drop = [w for w in a if w not in dest] or a
        if _dedup(a_drop) == _dedup(b):
            return {"level": 3, "kind": "full", "extra": [], "loose": False, "ordered": True}
        if mode == "lenient":
            a = a_drop
    fwd = [_best(w, b, True) for w in a]
    if all([k is not None for k in fwd]):
        if title_dirs and not _places_follow(a, b):
            return none  # 'Paris to London' is not 'London to Paris'
        if all([k == "exact" for k in fwd]):
            # Same words in another order ('madrid valencia train' / 'Train Valencia
            # Madrid') can be the other trip: by title it is only offered.
            ordered = _dedup([w for w in a if w in b]) == _dedup([w for w in b if w in a])
            return {"level": 3, "kind": "full", "extra": [], "loose": False, "ordered": ordered}
        kind = "ending" if "ending" in fwd else "abbrev"
        return {"level": 2, "kind": kind, "extra": [], "loose": False}
    back = [_best(w, a) for w in b]
    if all([k in ("exact", "ending") for k in back]):
        extra = [w for w in a if _best(w, b) is None]
        return {"level": 2, "kind": "reverse", "extra": extra, "loose": "ending" in back}
    return none


@pyscript_compile  # noqa: F821
def _shares_word(words: list, title) -> bool:
    """True if the title has one of these words, exactly or in another form
    ('garcia' / 'Garcias'). Filler and direction words never count."""
    import re
    import unicodedata

    skip = {
        "the", "an", "my", "our", "your", "his", "her", "their", "with", "and", "of",
        "at", "in", "on", "for", "el", "la", "los", "las", "un", "una", "unos", "unas",
        "mi", "mis", "tu", "tus", "su", "sus", "con", "y", "e", "amb", "i", "els",
        "les", "meu", "meva", "lo", "en", "na", "l", "d", "n", "to", "from", "a", "de",
        "del", "al", "para", "por", "desde", "hacia", "into", "towards", "cap", "fins", "per",
    }
    endings = ("s", "es", "ing", "ings", "ed", "a", "as", "o", "os", "er", "ers", "e")

    def _ending(x, y):
        short, long_ = (x, y) if len(x) < len(y) else (y, x)
        if len(short) < 3 or not long_.startswith(short):
            return False
        rest = long_[len(short):]
        if len(rest) >= 2 and rest[0] == short[-1] and rest[1:] in endings:
            rest = rest[1:]
        return rest in endings

    text = unicodedata.normalize("NFKD", "" if title is None else str(title))
    text = "".join([c for c in text if not unicodedata.combining(c)])
    text = re.sub(r"['’]s\b", "", " ".join(text.lower().split()))
    have = [w for w in re.split(r"[\W_]+", text) if w and w not in skip]
    for w in words:
        if w in skip:
            continue
        if w in have or [x for x in have if _ending(w, x)]:
            return True
    return False


@pyscript_compile  # noqa: F821
def _wall_time_exists(naive) -> bool:
    """False for a local time skipped by a daylight-saving change (02:30 on the
    spring-forward day): the calendar stores such a time an hour later."""
    from datetime import timezone

    from homeassistant.util import dt as dt_util

    tz = dt_util.get_default_time_zone()
    back = naive.replace(tzinfo=tz).astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)
    return back == naive


@pyscript_compile  # noqa: F821
def _to_local_iso(value):
    """A timed start/end with an offset, in local time (an event kept in another
    time zone is shown on the household's day). Dates and anything else unchanged."""
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    text = "" if value is None else str(value)
    if len(text) <= 10:
        return value
    try:
        parsed = datetime.fromisoformat(text.replace(" ", "T", 1))
    except ValueError:
        return value
    if parsed.tzinfo is None:
        return value
    return dt_util.as_local(parsed).isoformat()


@pyscript_compile  # noqa: F821
def _fold_title(text) -> str:
    """A title folded for comparison: case, accents and spacing ignored."""
    import unicodedata

    text = unicodedata.normalize("NFKD", "" if text is None else str(text))
    text = "".join([c for c in text if not unicodedata.combining(c)])
    return " ".join(text.lower().split())


@pyscript_compile  # noqa: F821
def _top_titles(occ: list) -> list:
    """The title(s) most occurrences of a repeating event carry: the series' own
    title (several on a tie), in order of first appearance. An occurrence
    renamed in the calendar app doesn't change it."""
    import unicodedata

    def _fold(text):
        text = unicodedata.normalize("NFKD", "" if text is None else str(text))
        text = "".join([c for c in text if not unicodedata.combining(c)])
        return " ".join(text.lower().split())

    counts = {}
    first = {}
    order = []
    for ev in occ:
        key = _fold(ev.get("summary"))
        if key not in counts:
            counts[key] = 0
            first[key] = ev.get("summary") or ""
            order.append(key)
        counts[key] += 1
    if not counts:
        return []
    best = max(counts.values())
    return [first[k] for k in order if counts[k] == best]


@pyscript_compile  # noqa: F821
def _occurrence_fields_present() -> bool:
    """True if calendar_utils returns recurrence_id + rrule (the 2026-11-05 patch).

    Without them a uid alone can't tell a one-off event from a repeating one
    whose other occurrences are far away (a yearly birthday), and a uid-only
    delete removes the whole series.
    """
    try:
        from custom_components.calendar_utils import const as cu_const
    except Exception:  # noqa: BLE001
        return False
    fields = set(getattr(cu_const, "LIST_EVENT_FIELDS", ()))
    return {"recurrence_id", "rrule"} <= fields


def _txt(value):
    """Service arguments can arrive as numbers or None; treat them as text."""
    return "" if value is None else str(value)


def _list_starts(events, limit=5):
    shown = [f"{e.get('summary', '')} {e.get('start', '')}" for e in events[:limit]]
    text = ", ".join(shown)
    if len(events) > limit:
        text += f" and {len(events) - limit} more"
    return text


def _elapsed(t_start):
    return round((time.monotonic() - t_start) * 1000, 1)


def _norm_ws(text):
    return " ".join(_txt(text).split())


def _missing_fields_error(op):
    log.error(  # noqa: F821
        "calendar_utils does not return recurrence_id/rrule (its 2026-11-05 "
        "LIST_EVENT_FIELDS patch is missing): voice delete/edit is refused"
    )
    return {
        "status": "error", "op": op,
        "error": (
            "Calendar Utils isn't returning occurrence ids (its local patch is "
            "missing), so I can't tell whether this event repeats and could delete "
            "more than asked. Nothing was changed. Tell the user the calendar "
            "tools need fixing; don't retry with a different scope."
        ),
    }


def _no_occurrence(op, day):
    return {
        "status": "disambiguation", "op": op,
        "error": (
            f"That uid's repeating event has no occurrence on {day}: it may have been "
            "changed by an earlier edit (an edited occurrence is saved as a separate event "
            "with a new uid) or deleted, or the uid is another event's. Search again by "
            "title and date. Don't pick another occurrence instead."
        ),
        "matches": [], "count": 0,
    }


def _mismatch(op, target, said):
    return {
        "status": "disambiguation", "op": op,
        "error": (
            f"That uid is '{target.get('summary', '')}' on {(target.get('start') or '')[:10]}, "
            f"not '{said}'. Confirm which event is meant (search again by title and date)."
        ),
        "matches": _brief([target], 1), "count": 1,
    }


def _both(op, target, others, said, day=""):
    """Two events fit what was said. The alternatives are listed nearest the day
    meant (the date sent, else the uid's own date), the best-fitting first."""
    day = day or (target.get("start") or "")[:10]
    best = [e for e in others if _title_fit(said, e.get("summary"))["level"] == 3]
    rest = [e for e in others if e not in best]
    ordered = _offer_order(best, day) + _offer_order(rest, day)
    other = ordered[0]
    return {
        "status": "disambiguation", "op": op,
        "error": (
            f"That uid is '{target.get('summary', '')}' on {(target.get('start') or '')[:10]}; "
            f"'{other.get('summary', '')}' on {(other.get('start') or '')[:10]} also fits "
            f"'{said}'. Ask the user which one they mean, then call again with that "
            "event's uid (and recurrence_id, for one occurrence of a repeating event) "
            "and its exact title as summary."
        ),
        "matches": _brief([target] + ordered, 5), "count": 1 + len(ordered),
    }


def _title_problem(op, summary, target, occ, window, multi="", mains=None, start_date=""):
    """None if the title sent fits the event about to be acted on; otherwise a
    ready disambiguation. With multi (delete entire_series / this_and_future),
    an occurrence renamed in the calendar app needs the series named by its own
    title first."""
    title = target.get("summary") or ""
    when = (target.get("start") or "")[:10]
    said = _txt(summary).strip()
    if multi and mains:
        if _fold_title(title) not in [_fold_title(m) for m in mains]:
            if said and [
                m for m in mains
                if _title_fit(said, m)["level"] == 3 and _title_fit(said, m).get("ordered", True)
            ]:
                return None  # the user named the series itself (its words in its order)
            main = mains[0]
            if multi == "this_and_future":
                choice = f"only this occurrence, or this and every later occurrence of '{main}'"
            else:
                choice = f"only this occurrence or the whole '{main}' series"
            return {
                "status": "disambiguation", "op": op,
                "error": (
                    f"'{title}' on {when} is one occurrence of the repeating event '{main}' "
                    f"({len(occ)} occurrences found). Ask the user whether they mean {choice}. "
                    f"For the series, call again with summary '{main}'; for this occurrence "
                    "only, use scope this_instance."
                ),
                "matches": _brief([target], 1), "count": 1,
            }
    if not said:
        return None
    fit = _title_fit(said, title)
    if fit["level"] == 3 and fit.get("ordered", True):
        return None
    if fit["level"] == 3:
        if multi:
            # A whole-series / from-here-on delete never goes ahead on the same words
            # in another order: 'Valencia-Madrid' is not the 'Madrid-Valencia' series.
            return _mismatch(op, target, said)
        # The words in another order ('tren valencia barcelona' / 'Tren Barcelona-
        # Valencia'): this uid is meant unless another event fits the words too.
        rivals = [
            e for e in window
            if e.get("uid") != target.get("uid") and (
                _title_fit(said, e.get("summary"))["level"] == 3
                or _title_fit(said, e.get("summary"), "lenient")["level"] == 3
            )
        ]
        return _both(op, target, rivals, said, start_date or when) if rivals else None
    if fit["level"] == 0:
        return _mismatch(op, target, said)
    others = [
        e for e in window
        if not (e.get("uid") == target.get("uid") and _occ_key(e) == _occ_key(target))
    ]
    day = start_date or when
    if fit["kind"] == "reverse" and fit.get("loose"):
        # Every title word was said, but one only in another form: 'cumpleaños de
        # Daniel' with the uid of 'Cumpleaños Daniela'. That can be another person.
        return _mismatch(op, target, said)
    # A rival is any other event the words fit fully, also when the destination
    # or genitive words are left out ('cumpleaños de Ana' / 'Cumpleaños Ana López').
    exact = [
        e for e in others
        if _title_fit(said, e.get("summary"))["level"] == 3
        or _title_fit(said, e.get("summary"), "lenient")["level"] == 3
    ]
    if fit["kind"] in ("abbrev", "ending"):
        # Another form of a word can name another person ('Marco' / 'Marcos',
        # 'Victor' / 'Victoria'), and a date can't tell them apart: ask whenever an
        # event fits the words exactly.
        return _both(op, target, exact, said, day) if exact else None
    named = [e for e in others if _shares_word(fit["extra"], e.get("summary"))]
    return _both(op, target, named, said, day) if named else None


def _calendar_down(cal_entity):
    """True while the calendar entity is unavailable (its last sync failed): HA
    then drops calendar.create_event without an error."""
    try:
        return state.get(cal_entity) == "unavailable"  # noqa: F821
    except Exception:  # noqa: BLE001
        return False


def _down_error(op):
    return {
        "status": "error", "op": op,
        "error": (
            "The calendar can't be reached right now (its last sync failed). Try again "
            "in a few minutes. Nothing was changed."
        ),
    }


def _ev_key(ev):
    return (ev.get("uid") or "",) + _occ_key(ev)


def _pick_copy(after, before_keys, data):
    """(event, several): the event a create just made. Its start must be the time
    asked for; only a time skipped by a daylight-saving change may land within an
    hour. With several candidates no uid can be trusted (several=True)."""
    title = _fold_title(data.get("summary"))
    new = [
        e for e in after
        if _ev_key(e) not in before_keys and _fold_title(e.get("summary")) == title
    ]
    if data.get("start_date"):
        hits = [
            e for e in new
            if "T" not in (e.get("start") or "") and (e.get("start") or "")[:10] == data["start_date"]
        ]
    else:
        want = _parse_when(data.get("start_date_time"))
        hits = [] if want is None else [e for e in new if _parse_when(e.get("start")) == want]
        if not hits and want is not None and not _wall_time_exists(want):
            hits = [
                e for e in new
                if _parse_when(e.get("start")) is not None
                and abs((_parse_when(e.get("start")) - want).total_seconds()) <= 3600
            ]
    if not hits:
        return None, False
    return hits[0], len(hits) > 1


def _copy_day(data):
    """The local day an event about to be created starts on (an offset in the
    time is converted: an event kept in another time zone can show another date)."""
    if data.get("start_date"):
        return data["start_date"]
    when = _parse_when(data.get("start_date_time"))
    return when.strftime("%Y-%m-%d") if when else (data.get("start_date_time") or "")[:10]


async def _window_events(cal_entity, near_date=""):
    """Every event from 30 days back to 400 days ahead, plus the week around
    near_date when that lies outside. Returns (events, error, searched) —
    searched describes the windows looked at, for messages.
    """
    today = datetime.now()
    windows = [(
        (today - timedelta(days=_WIDE_BACK_DAYS)).strftime("%Y-%m-%d"),
        (today + timedelta(days=_WIDE_AHEAD_DAYS)).strftime("%Y-%m-%d"),
    )]
    if near_date:
        n_day = datetime.strptime(near_date, "%Y-%m-%d")
        n_win = (
            (n_day - timedelta(days=_NEARBY_BACK_DAYS)).strftime("%Y-%m-%d"),
            (n_day + timedelta(days=7)).strftime("%Y-%m-%d"),
        )
        if n_win[0] < windows[0][0] or n_win[1] > windows[0][1]:
            windows.append(n_win)
    found = {}
    for w_start, w_end in windows:
        res = await calendar_find_events(
            summary="", start_date=w_start, end_date=w_end,
            calendar_entity=cal_entity, full=True,
        )
        if res.get("status") != "ok":
            return [], res, ""
        for m in res.get("matches", []):
            found[(m.get("uid") or "",) + _occ_key(m)] = m
    searched = " and ".join([f"{a} to {b}" for a, b in windows])
    return _by_start(list(found.values())), None, searched


async def _day_events(cal_entity, day):
    """Every event from the day before to the day after, with every field.
    Returns (events, error)."""
    try:
        d = datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return [], {"status": "error", "error": f"bad day '{day}'"}
    res = await calendar_find_events(
        summary="",
        start_date=(d - timedelta(days=1)).strftime("%Y-%m-%d"),
        end_date=(d + timedelta(days=1)).strftime("%Y-%m-%d"),
        calendar_entity=cal_entity, full=True,
    )
    if res.get("status") != "ok":
        return [], res
    return res.get("matches", []), None


async def _series_titles(cal_entity, event_uid, occ):
    """The repeating event's own title(s). A yearly series shows one or two
    occurrences in the usual window, so it is read further ahead first."""
    pool = {}
    for o in occ:
        pool[_occ_key(o)] = o
    if len(pool) < 3:
        today = datetime.now()
        res = await calendar_find_events(
            summary="",
            start_date=(today + timedelta(days=_WIDE_AHEAD_DAYS + 1)).strftime("%Y-%m-%d"),
            end_date=(today + timedelta(days=_SERIES_AHEAD_DAYS)).strftime("%Y-%m-%d"),
            calendar_entity=cal_entity, full=True,
        )
        if res.get("status") == "ok":
            for m in res.get("matches", []):
                if m.get("uid") == event_uid:
                    pool[_occ_key(m)] = m
    return _top_titles(_by_start(list(pool.values())))


async def _uid_occurrences(cal_entity, event_uid, near_date=""):
    """Every occurrence of one uid in the windows _window_events reads (all
    occurrences of a repeating event share the uid). Returns (list, error, searched)."""
    events, err, searched = await _window_events(cal_entity, near_date)
    if err:
        return [], err, ""
    return [e for e in events if e.get("uid") == event_uid], None, searched


async def _resolve_uid(op, cal_entity, event_uid, recurrence_id, start_date, series_ok, summary="", multi=""):
    """Pick the exact event a uid (plus optional recurrence_id/date) names, then
    check it against the title sent with it.

    Returns (target, occurrences, series titles, problem). problem is a ready
    result (error or disambiguation) when the uid can't be resolved safely.
    """
    window, err, searched = await _window_events(cal_entity, start_date)
    if err:
        return None, [], [], dict(err, op=op)
    occ = [e for e in window if e.get("uid") == event_uid]
    if not occ:
        return None, [], [], {
            "status": "error", "op": op,
            "error": f"No event with that uid between {searched}. Nothing was changed.",
        }
    said = _txt(summary).strip()
    # The series' own title(s), read further ahead for a yearly series.
    mains = await _series_titles(cal_entity, event_uid, occ) if multi else []
    # A uid whose event has nothing to do with the words sent: say that first.
    unrelated = said and not [o for o in occ if _title_fit(said, o.get("summary"))["level"] > 0]
    if unrelated and not [m for m in mains if _title_fit(said, m)["level"] == 3]:
        return None, occ, [], _mismatch(op, _offer_order(occ, start_date)[0], said)

    def _offer(text, candidates):
        ordered = _offer_order(candidates, start_date)
        shown = _brief(ordered, _LIST_LIMIT)
        more = f" Showing {len(shown)} of {len(candidates)}." if len(candidates) > len(shown) else ""
        return {
            "status": "disambiguation", "op": op,
            "error": text + more,
            "matches": shown, "count": len(candidates),
        }

    if recurrence_id:
        hits = [o for o in occ if o.get("recurrence_id") == recurrence_id]
        if not hits:
            text = (
                "That event has no occurrence with this recurrence_id: it may have been "
                "changed by an earlier edit (an edited occurrence is saved as a separate "
                "event with a new uid) or deleted. Search again by title and date. The "
                "occurrences listed are on other dates; use one only if the user names its date."
            )
            return None, occ, [], {
                "status": "disambiguation", "op": op,
                "error": text.replace(
                    " The occurrences listed are on other dates; use one only if the user names its date.",
                    " Don't pick another occurrence instead.",
                ),
                "matches": [], "count": 0,
            }
        if start_date and not _match_events(hits, "", start_date):
            return None, occ, [], _offer(
                f"That recurrence_id is not the occurrence on {start_date}. Pick the one meant.",
                hits + _match_events(occ, "", start_date),
            )
        target = hits[0]
    else:
        repeating = len(occ) > 1 or any([bool(o.get("recurrence_id") or o.get("rrule")) for o in occ])
        if not repeating:
            # A one-off: a date sent with its uid must be the event's own day.
            if start_date and not _match_events(occ, "", start_date):
                own = occ[0]
                own_day = (own.get("start") or "")[:10]
                twins = _by_start([
                    e for e in window
                    if e.get("uid") != event_uid and _match_events([e], "", start_date)
                    and (
                        _fold_title(e.get("summary")) == _fold_title(own.get("summary"))
                        or (said and _title_fit(said, e.get("summary"))["level"] >= 2)
                        or (said and _match_events([e], said, ""))
                    )
                ])
                if twins:
                    return None, occ, [], {
                        "status": "disambiguation", "op": op,
                        "error": (
                            f"That uid is '{own.get('summary', '')}' on {own_day}, not on "
                            f"{start_date}, and on {start_date} there is "
                            f"'{twins[0].get('summary', '')}'. Ask the user which one they mean, "
                            "then call again with that event's uid (and recurrence_id, for one "
                            "occurrence of a repeating event) and its exact title as summary."
                        ),
                        "matches": _brief([own] + twins, 5), "count": 1 + len(twins),
                    }
                hint = ""
                if op == "edit":
                    hint = (
                        " start_date only finds the event; a new date goes in "
                        "new_start_date or new_start_date_time."
                    )
                return None, occ, [], {
                    "status": "disambiguation", "op": op,
                    "error": (
                        f"That uid is '{own.get('summary', '')}' on {own_day}, not on "
                        f"{start_date}, and nothing on {start_date} fits. If this is the event "
                        f"the user means, call again with its uid and without start_date "
                        f"(or with start_date {own_day})." + hint
                    ),
                    "matches": _brief(occ, 1), "count": 1,
                }
            target = occ[0]
        elif series_ok:
            if start_date:
                day_hits = _match_events(occ, "", start_date)
                if not day_hits:
                    return None, occ, [], _no_occurrence(op, start_date)
                target = day_hits[0]
            else:
                target = occ[0]
        else:
            day_hits = _match_events(occ, "", start_date) if start_date else []
            if start_date and not day_hits:
                return None, occ, [], _no_occurrence(op, start_date)
            if len(day_hits) != 1:
                return None, occ, [], _offer(
                    f"That uid is a repeating event ({len(occ)} occurrences found). Pick the occurrence: pass its uid and recurrence_id, or its date as start_date.",
                    day_hits or occ,
                )
            target = day_hits[0]

    if multi and series_ok and not recurrence_id and not start_date:
        # The whole series: stand for it with an occurrence carrying its title.
        folded = [_fold_title(m) for m in mains]
        carriers = [o for o in occ if _fold_title(o.get("summary")) in folded]
        if carriers:
            target = carriers[0]
    problem = _title_problem(op, summary, target, occ, window, multi, mains, start_date)
    if problem:
        return None, occ, mains, problem
    return target, occ, mains, None


@service(supports_response="only")  # noqa: F821
async def calendar_find_events(
    summary: str = "",
    start_date: str = "",
    end_date: str = "",
    calendar_entity: str = "",
    full: bool = False,
):
    """
    yaml
    name: Calendar Find Events
    description: >-
      Search for calendar events by summary and/or date range. Returns
      matching events with UIDs (and recurrence_id for an occurrence of a
      repeating event) for use in delete/edit operations. When a title search
      matches nothing, nearby_matches / other_events say what is there instead.
      Uses calendar_utils.get_events for UID access.
    fields:
      summary:
        name: Summary
        description: "Search term to match against event titles (substring, case-insensitive). Leave empty to list every event in the range (with start_date only: that day)."
        selector:
          text: {}
      start_date:
        name: Start Date
        description: "Start of search window: YYYY-MM-DD. Defaults to today. Given without end_date, results are limited to events on that day."
        selector:
          text: {}
      end_date:
        name: End Date
        description: "End of search window: YYYY-MM-DD. Defaults to start + 7 days."
        selector:
          text: {}
      calendar_entity:
        name: Calendar Entity
        description: "Calendar to search. Empty = default main calendar."
        selector:
          entity:
            domain: calendar
    """
    t_start = time.monotonic()

    cal_entity = _txt(calendar_entity).strip()
    if not cal_entity:
        cal_entity = _get_calendar_entities()[0]

    # Normalise the dates ('2026-11-6' -> '2026-11-06'); reject anything else.
    now = datetime.now()
    sd = _norm_date(start_date)
    ed = _norm_date(end_date)
    if sd is None or ed is None:
        return {
            "status": "error", "op": "find",
            "error": f"Dates must be YYYY-MM-DD (got start_date='{_txt(start_date)}', end_date='{_txt(end_date)}').",
            "elapsed_ms": _elapsed(t_start),
        }
    # A start date with no end date means "that day".
    one_day = sd if (sd and not ed) else ""
    if not sd:
        sd = now.strftime("%Y-%m-%d")
    if not ed:
        ed = (datetime.strptime(sd, "%Y-%m-%d") + timedelta(days=7)).strftime("%Y-%m-%d")
    # For one day, also read a few days before: an "approximate" date can be
    # just after the event, and nearby_matches should still find it.
    fetch_sd = sd
    if one_day:
        fetch_sd = (datetime.strptime(sd, "%Y-%m-%d") - timedelta(days=_NEARBY_BACK_DAYS)).strftime("%Y-%m-%d")

    # Fetch events with UIDs via calendar_utils
    try:
        result = calendar_utils.get_events(  # noqa: F821
            entity_id=cal_entity,
            start_date_time=f"{fetch_sd} 00:00:00",
            end_date_time=f"{ed} 23:59:59",
        )
        resp = await result

        events = []
        if isinstance(resp, dict):
            events = resp.get("events", [])
        elif isinstance(resp, list):
            events = resp

    except Exception as exc:
        log.error(f"cal_find: fetch failed: {exc}")  # noqa: F821
        return {
            "status": "error", "op": "find",
            "error": str(exc), "elapsed_ms": _elapsed(t_start),
        }

    # Times in local time: the date the agent reads (and sends back) is then the
    # household's day, the one matched below.
    events = [
        dict(e, start=_to_local_iso(e.get("start")), end=_to_local_iso(e.get("end")))
        if isinstance(e, dict) else e
        for e in events
    ]
    query = _txt(summary).strip()
    pool = _match_events(events, "", one_day) if one_day else events
    partial = []
    if query:
        # Act-able matches have the words sent as whole words (word endings
        # aside); a title that only contains them inside a longer word ('spa' in
        # 'Spanish class') is listed apart, for confirmation.
        matched = [
            e for e in pool
            if _title_fit(query, e.get("summary"))["level"] == 3
            and _title_fit(query, e.get("summary")).get("ordered", True)
        ]
        loose = [
            e for e in pool
            if e not in matched and (
                _title_fit(query, e.get("summary"))["kind"] in ("abbrev", "ending", "reverse")
                or _title_fit(query, e.get("summary"))["level"] == 3
                or _title_fit(query, e.get("summary"), "lenient")["level"] == 3
            )
        ]
        inside = [e for e in _match_events(pool, query, "") if e not in matched and e not in loose]
        partial = loose + inside
    else:
        matched = pool

    find_result = {
        "status": "ok",
        "op": "find",
        "matches": matched,
        "count": len(matched),
        "search_range": one_day or f"{sd} to {ed}",
    }
    notes = []
    if partial:
        # The same words in another order first: the closest of the partial matches.
        # The internal (full) caller gets the whole list, so no rival is missed.
        near = [e for e in partial if _title_fit(query, e.get("summary"))["level"] == 3]
        rest = [e for e in partial if e not in near]
        find_result["partial_matches"] = _brief(
            _by_start(near) + _by_start(rest), _AGENT_LIMIT if full else _LIST_LIMIT,
        )
        notes.append(
            f"partial_matches has titles that match '{query}' only partly (another form of "
            "a word, such as a plural or a different name; part of a word; fewer words; or "
            "the same words in another order): confirm with the user before deleting or "
            "editing one."
        )

    # A title search that finds nothing still says what IS there, so the agent
    # can answer ("no dentist on Friday, but...") or ask. Delete and edit never
    # act on these lists without a new, explicit request.
    if not matched and query:
        where = f"on {one_day}" if one_day else f"between {sd} and {ed}"
        note = f"No event {where} has '{query}' as a whole word in its title."
        nearby = []
        if one_day:
            nearby = [e for e in events if _title_fit(query, e.get("summary"))["level"] == 3]
        others = _match_events(events, "", one_day) if one_day else events
        others = [e for e in others if e not in partial]
        if nearby:
            find_result["nearby_matches"] = _brief(nearby, _LIST_LIMIT)
            note += f" nearby_matches has events with that title from {fetch_sd} to {ed}."
        if others:
            find_result["other_events"] = _brief(others, _AGENT_LIMIT)
            note += f" other_events lists everything {where}"
            if len(others) > _AGENT_LIMIT:
                note += f" (the first {_AGENT_LIMIT} of {len(others)})"
            note += "."
        if nearby or others:
            note += " None of these matched exactly: confirm with the user before deleting or editing one."
        notes.insert(0, note)

    if not full and len(matched) > 5:
        # A long list for the agent: no descriptions, at most _AGENT_LIMIT
        # events, in start order. A short list (the usual find-then-edit)
        # keeps every field.
        ordered = _by_start(matched)
        find_result["matches"] = _brief(ordered, _AGENT_LIMIT)
        find_result["descriptions_omitted"] = True
        note = (
            "Descriptions are left out of lists longer than 5 events: to read or "
            "change an event's description, find that event by its title and date."
        )
        if len(ordered) > _AGENT_LIMIT:
            last = (ordered[_AGENT_LIMIT - 1].get("start") or "")[:10]
            find_result["truncated"] = True
            note += (
                f" Showing the first {_AGENT_LIMIT} of {len(ordered)} events (up to {last}). "
                f"For the rest, search again with the same summary, start_date {last} "
                f"and end_date_time {one_day or ed}."
            )
        notes.append(note)
    if notes:
        find_result["note"] = " ".join(notes)

    find_result["elapsed_ms"] = _elapsed(t_start)
    log.info(  # noqa: F821
        f"cal_find: query='{query}' range={fetch_sd}..{ed} day='{one_day}' "
        f"fetched={len(events)} matched={len(matched)} "
        f"nearby={len(find_result.get('nearby_matches', []))} "
        f"other={len(find_result.get('other_events', []))} {find_result['elapsed_ms']}ms"
    )
    return find_result


async def _find_one(op, summary, start_date, cal_entity, series_ok):
    """Find the single event a summary (+ optional date) names.

    Returns (target, problem). With series_ok, several occurrences of ONE
    repeating event count as a single target. Only titles that have the words
    sent as whole words are acted on; a match inside a word is offered instead.
    """
    if not summary.strip():
        return None, {
            "status": "error", "op": op,
            "error": "Either uid or summary is required",
        }
    find_result = await calendar_find_events(
        summary=summary, start_date=start_date, calendar_entity=cal_entity, full=True,
    )
    if find_result.get("status") != "ok":
        return None, dict(find_result, op=op)
    matches = find_result.get("matches", [])
    if not matches:
        partial = find_result.get("partial_matches") or []
        if partial:
            return None, {
                "status": "disambiguation", "op": op,
                "error": (
                    f"No event on {find_result.get('search_range')} has '{summary.strip()}' as a "
                    "whole word in its title; these match it only partly (another form of a "
                    "word, such as a plural or a different name; part of a word; fewer words; or "
                    "the same words in another order). "
                    "Confirm which one (if any) is meant, then call again with its uid (and "
                    "recurrence_id, for one occurrence of a repeating event) and its exact title "
                    "as summary."
                ),
                "matches": partial, "count": len(partial),
            }
        nearby = find_result.get("nearby_matches") or []
        if nearby:
            return None, {
                "status": "disambiguation", "op": op,
                "error": (
                    f"No '{summary}' on {find_result.get('search_range')}. These have that "
                    "title close to that day: confirm which one (if any) is meant, then act "
                    "on it with its uid and without start_date."
                ),
                "matches": nearby, "count": len(nearby),
            }
        return None, {
            "status": "error", "op": op,
            "error": f"No events matching '{summary}' found ({find_result.get('search_range')}). Nothing was changed.",
        }
    same_uid = len({m.get("uid") for m in matches}) == 1
    if len(matches) > 1 and not (series_ok and same_uid):
        shown = _brief(_offer_order(matches, start_date), _LIST_LIMIT)
        return None, {
            "status": "disambiguation", "op": op,
            "error": f"Multiple events match '{summary}'. Be more specific or provide a date.",
            "matches": shown, "count": len(matches),
        }
    # Another form of the word nearby ('swimming' with 'Swimming lesson' and 'Swim')
    # can be what the user means: ask instead of picking the exact word.
    rivals = [
        p for p in (find_result.get("partial_matches") or [])
        if p.get("uid") != matches[0].get("uid") and (
            _title_fit(summary, p.get("summary"))["kind"] in ("ending", "abbrev")
            or _title_fit(summary, p.get("summary"), "lenient")["level"] == 3
        )
    ]
    if rivals:
        return None, {
            "status": "disambiguation", "op": op,
            "error": (
                f"'{matches[0].get('summary', '')}' has '{summary.strip()}' exactly, but "
                f"'{rivals[0].get('summary', '')}' may be meant too. Ask the user which one "
                "they mean, then call again with that event's uid (and recurrence_id, for one "
                "occurrence of a repeating event) and its exact title as summary."
            ),
            "matches": _brief([matches[0]], 1) + rivals[:4], "count": 1 + len(rivals),
        }
    return matches[0], None


async def _resolve_target(op, cal_entity, summary, start_date, uid, recurrence_id, series_ok, multi=""):
    """Shared by delete and edit: (target, occurrences, rid, series titles, problem)."""
    event_uid = uid
    rid = recurrence_id
    if not event_uid:
        target, problem = await _find_one(op, summary, start_date, cal_entity, series_ok)
        if problem:
            return None, [], "", [], problem
        event_uid = target.get("uid", "")
        if not event_uid:
            return None, [], "", [], {
                "status": "error", "op": op,
                "error": f"Matched event has no UID — cannot {op}",
            }
        # The event found by title + date wins over a recurrence_id passed in.
        target_rid = target.get("recurrence_id") or ""
        if rid and rid != target_rid:
            return None, [], "", [], {
                "status": "disambiguation", "op": op,
                "error": (
                    f"The '{summary}' found for that date is not the occurrence the "
                    "recurrence_id names. Confirm which one is meant."
                ),
                "matches": _brief([target], _LIST_LIMIT), "count": 1,
            }
        rid = target_rid
        occ, err, _searched = await _uid_occurrences(cal_entity, event_uid, start_date)
        if err:
            return None, [], "", [], dict(err, op=op)
        if not occ:
            occ = [target]
        mains = await _series_titles(cal_entity, event_uid, occ) if multi else []
        problem = _title_problem(op, summary, target, occ, [], multi, mains, start_date)
        if problem:
            return None, [], "", [], problem
        return target, occ, rid, mains, None
    target, occ, mains, problem = await _resolve_uid(
        op, cal_entity, event_uid, rid, start_date, series_ok, summary, multi,
    )
    if problem:
        return None, [], "", [], problem
    return target, occ, target.get("recurrence_id") or rid, mains, None


async def _delete_and_check(cal_entity, delete_data, expected, occ_before, event_uid, near_date=""):
    """Delete, wait for the calendar, then confirm exactly `expected` is gone.

    Returns (kind, message): kind None when everything is as asked,
    "refused" when the calendar rejected the delete and nothing changed, or
    "mismatch" when the outcome differs from what was asked (too much or too
    little removed, or an error whose effect couldn't be checked).
    """
    refused = ""
    try:
        calendar_utils.delete_event_by_uid(blocking=True, **delete_data)  # noqa: F821
    except Exception as exc:
        refused = str(exc)
        # The calendar may have applied the delete before failing, and HA only
        # refreshes its copy after a delete that returns: ask for a refresh so
        # the check below reads the calendar's real state.
        try:
            homeassistant.update_entity(blocking=True, entity_id=cal_entity)  # noqa: F821
        except Exception as exc2:
            log.warning(f"cal_delete: refresh after the failed delete failed: {exc2}")  # noqa: F821

    # Read the same windows the lookup before the delete read.
    occ_after, err, _searched = await _uid_occurrences(cal_entity, event_uid, near_date)
    if err:
        if refused:
            return "mismatch", (
                f"The calendar returned an error ({refused}) and the result couldn't "
                "be checked; check the calendar before trying again."
            )
        log.warning(f"cal_delete: post-delete check failed: {err.get('error')}")  # noqa: F821
        return None, ""
    after = {_occ_key(o) for o in occ_after}
    expected_keys = {_occ_key(o) for o in expected}
    still_there = [o for o in expected if _occ_key(o) in after]
    also_gone = [
        o for o in occ_before
        if _occ_key(o) not in expected_keys and _occ_key(o) not in after
    ]
    went = len(still_there) < len(expected)
    if not still_there and not also_gone:
        if refused:
            # e.g. 404/410 on a retry: what was asked is gone, and nothing else
            log.info(f"cal_delete: delete raised ({refused}) but the event is gone")  # noqa: F821
        return None, ""
    if refused and not went and not also_gone:
        return "refused", (
            f"The calendar returned an error ({refused}) and still lists "
            f"{_list_starts(still_there)}. Check the calendar app before trying again."
        )
    parts = []
    if also_gone:
        parts.append(f"The calendar removed more than asked: {_list_starts(also_gone)} also disappeared.")
    if still_there:
        if also_gone:
            parts.append(f"It still lists {_list_starts(still_there)}.")
        elif went:
            parts.append(f"Only part of it was removed: it still lists {_list_starts(still_there)}.")
        else:
            parts.append(
                f"The calendar accepted the delete but still lists {_list_starts(still_there)}. "
                "Check the calendar app before trying again."
            )
    if refused:
        parts.append(f"(The calendar also returned an error: {refused}.)")
    msg = " ".join(parts)
    log.error(f"cal_delete: mismatch uid={event_uid}: {msg}")  # noqa: F821
    return "mismatch", msg


@service(supports_response="only")  # noqa: F821
async def calendar_delete_event(
    summary: str = "",
    start_date: str = "",
    uid: str = "",
    recurrence_id: str = "",
    scope: str = "this_instance",
    calendar_entity: str = "",
):
    """
    yaml
    name: Calendar Delete Event
    description: >-
      Delete a calendar event. Finds by summary+date or uses provided UID.
      Supports recurring event scopes: this_instance, this_and_future, entire_series.
      One occurrence of a repeating event needs its recurrence_id; without one
      only entire_series is allowed. Uses calendar_utils.delete_event_by_uid.
    fields:
      summary:
        name: Summary
        description: "Event title to find (substring match). Not needed if uid provided."
        selector:
          text: {}
      start_date:
        name: Start Date
        description: "Date to search around: YYYY-MM-DD. Helps narrow matches."
        selector:
          text: {}
      uid:
        name: UID
        description: "Event UID (from a previous find). Skips search if provided."
        selector:
          text: {}
      recurrence_id:
        name: Recurrence ID
        description: "Recurring event instance ID (from find). For single-instance ops."
        selector:
          text: {}
      scope:
        name: Scope
        description: "Delete scope: this_instance, this_and_future, entire_series."
        default: this_instance
        selector:
          select:
            options:
              - this_instance
              - this_and_future
              - entire_series
      calendar_entity:
        name: Calendar Entity
        description: "Calendar entity. Empty = default main calendar."
        selector:
          entity:
            domain: calendar
    """
    t_start = time.monotonic()

    cal_entity = _txt(calendar_entity).strip()
    if not cal_entity:
        cal_entity = _get_calendar_entities()[0]

    summary = _txt(summary)
    event_uid = _txt(uid).strip()
    rid = _txt(recurrence_id).strip()
    effective_scope = _txt(scope).strip() or "this_instance"
    if effective_scope not in ("this_instance", "this_and_future", "entire_series"):
        effective_scope = "this_instance"
    series_ok = effective_scope == "entire_series"
    day = _norm_date(start_date)
    if day is None:
        return {
            "status": "error", "op": "delete",
            "error": f"start_date must be YYYY-MM-DD (got '{_txt(start_date)}'). Nothing was deleted.",
            "elapsed_ms": _elapsed(t_start),
        }
    fields_ok = _occurrence_fields_present()
    if not series_ok and not fields_ok:
        result = _missing_fields_error("delete")
        result["elapsed_ms"] = _elapsed(t_start)
        return result
    if _calendar_down(cal_entity):
        result = _down_error("delete")
        result["elapsed_ms"] = _elapsed(t_start)
        return result

    # ── Resolve exactly one event (or one series) ──
    multi = effective_scope if effective_scope in ("entire_series", "this_and_future") else ""
    target, occ, rid, mains, problem = await _resolve_target(
        "delete", cal_entity, summary, day, event_uid, rid, series_ok, multi,
    )
    if problem:
        problem["elapsed_ms"] = _elapsed(t_start)
        return problem
    event_uid = target.get("uid") or event_uid
    event_summary = target.get("summary") or summary.strip() or event_uid

    repeating = (
        bool(target.get("recurrence_id") or target.get("rrule"))
        or len(occ) > 1
    )

    # ── Never turn a one-occurrence delete into a whole-series delete ──
    if repeating and not series_ok and not rid:
        return {
            "status": "error", "op": "delete",
            "error": (
                "This is a repeating event, but the calendar gave no id for this "
                "occurrence, so it can't be deleted on its own. Nothing was deleted. "
                "Delete the whole series (scope entire_series) only if the user "
                "confirms they want every occurrence removed."
            ),
            "elapsed_ms": _elapsed(t_start),
        }

    # ── What will go ──
    delete_data = {"entity_id": cal_entity, "uid": event_uid}
    if not fields_ok:
        # Only reachable for an explicit entire_series delete: whether this uid
        # repeats can't be known without the occurrence fields.
        expected = occ
        reported_scope = "entire_series"
    elif not repeating:
        expected = [target]
        reported_scope = "single_event"
    elif series_ok:
        expected = occ
        reported_scope = "entire_series"
    else:
        delete_data["recurrence_id"] = rid
        if effective_scope == "this_and_future":
            delete_data["recurrence_range"] = "THISANDFUTURE"
            expected = [o for o in occ if _starts_at_or_after(o, target)]
        else:
            expected = [o for o in occ if _occ_key(o) == _occ_key(target)] or [target]
        reported_scope = effective_scope

    kind, problem_text = await _delete_and_check(cal_entity, delete_data, expected, occ, event_uid, day)
    if kind == "refused":
        return {
            "status": "error", "op": "delete",
            "error": problem_text,
            "summary": event_summary, "start": target.get("start", ""),
            "elapsed_ms": _elapsed(t_start),
        }
    if kind == "mismatch":
        return {
            "status": "error", "op": "delete",
            "error": problem_text,
            "summary": event_summary, "start": target.get("start", ""),
            "elapsed_ms": _elapsed(t_start),
        }

    if reported_scope == "entire_series" and mains:
        event_summary = mains[0]

    # ── Refresh L2/L1 ──
    try:
        await _promote_internal(False, True)
    except Exception as exc:
        log.warning(f"cal_delete: post-delete promote failed: {exc}")  # noqa: F821

    ok_result = {
        "status": "ok",
        "op": "delete",
        "summary": event_summary,
        "start": target.get("start", ""),
        "uid": event_uid,
        "scope": reported_scope,
        "calendar": cal_entity,
        "elapsed_ms": _elapsed(t_start),
    }
    if reported_scope in ("single_event", "this_instance"):
        ok_result["removed"] = len(expected)
    if not fields_ok:
        ok_result["note"] = (
            "Deleted everything with this uid. Calendar Utils isn't returning "
            "occurrence ids, so whether it was one event or a whole series couldn't "
            "be checked."
        )
    elif reported_scope == "single_event" and effective_scope != "this_instance":
        ok_result["note"] = "This was a single event, not part of a repeating series; nothing else was deleted."
    elif reported_scope == "this_and_future":
        ok_result["note"] = "This occurrence and every later one are deleted; earlier ones stay."
    elif reported_scope == "entire_series":
        ok_result["note"] = (
            f"The whole series is deleted ({len(expected)} occurrences between "
            f"{_WIDE_BACK_DAYS} days ago and {_WIDE_AHEAD_DAYS} days ahead were checked)."
        )

    log.info(  # noqa: F821
        f"cal_delete: deleted '{event_summary}' start={target.get('start', '')} "
        f"uid={event_uid} scope={reported_scope} removed={len(expected)} "
        f"{ok_result['elapsed_ms']}ms"
    )
    _set_result("ok", **ok_result)
    return ok_result


@service(supports_response="only")  # noqa: F821
async def calendar_edit_event(
    summary: str = "",
    start_date: str = "",
    uid: str = "",
    recurrence_id: str = "",
    new_summary: str = "",
    new_start_date_time: str = "",
    new_end_date_time: str = "",
    new_start_date: str = "",
    new_description: str = "",
    new_location: str = "",
    calendar_entity: str = "",
    add_to_description: str = "",
    description: str = "",
    location: str = "",
):
    """
    yaml
    name: Calendar Edit Event
    description: >-
      Edit a calendar event by saving an updated copy, then removing the
      original (so a failed save never loses the event). Finds by
      summary+date or uses provided UID. Applies new_* field overrides. Only
      supports single-instance editing — series editing not available.
    fields:
      summary:
        name: Summary
        description: "Event title to find (substring match). Not needed if uid provided."
        selector:
          text: {}
      start_date:
        name: Start Date
        description: "Date to search around: YYYY-MM-DD."
        selector:
          text: {}
      uid:
        name: UID
        description: "Event UID (from a previous find)."
        selector:
          text: {}
      recurrence_id:
        name: Recurrence ID
        description: "Recurring event instance ID."
        selector:
          text: {}
      new_summary:
        name: New Summary
        description: "Updated event title."
        selector:
          text: {}
      new_start_date_time:
        name: New Start Date/Time
        description: "Updated start: YYYY-MM-DD HH:MM."
        selector:
          text: {}
      new_end_date_time:
        name: New End Date/Time
        description: "Updated end: YYYY-MM-DD HH:MM."
        selector:
          text: {}
      new_start_date:
        name: New Start Date
        description: "Updated all-day date: YYYY-MM-DD."
        selector:
          text: {}
      new_description:
        name: New Description
        description: "New description. It must keep the current text: voice edits can add to a description but not remove or reword it."
        selector:
          text:
            multiline: true
      add_to_description:
        name: Add to Description
        description: "Text added at the end of the current description."
        selector:
          text:
            multiline: true
      new_location:
        name: New Location
        description: "Updated location."
        selector:
          text: {}
      calendar_entity:
        name: Calendar Entity
        description: "Calendar entity. Empty = default main calendar."
        selector:
          entity:
            domain: calendar
      description:
        name: Description (ignored)
        description: "Create-only field; an edit ignores it and says so."
        selector:
          text: {}
      location:
        name: Location (ignored)
        description: "Create-only field; an edit ignores it and says so."
        selector:
          text: {}
    """
    t_start = time.monotonic()

    cal_entity = _txt(calendar_entity).strip()
    if not cal_entity:
        cal_entity = _get_calendar_entities()[0]

    summary = _txt(summary)
    event_uid = _txt(uid).strip()
    rid = _txt(recurrence_id).strip()
    day = _norm_date(start_date)
    if day is None:
        return {
            "status": "error", "op": "edit",
            "error": f"start_date must be YYYY-MM-DD (got '{_txt(start_date)}'). Nothing was changed.",
            "elapsed_ms": _elapsed(t_start),
        }
    if not _occurrence_fields_present():
        result = _missing_fields_error("edit")
        result["elapsed_ms"] = _elapsed(t_start)
        return result
    if _calendar_down(cal_entity):
        result = _down_error("edit")
        result["elapsed_ms"] = _elapsed(t_start)
        return result

    ns_dt = _txt(new_start_date_time).strip()
    ne_dt = _txt(new_end_date_time).strip()
    ns_d = _txt(new_start_date).strip()
    n_summary = _txt(new_summary).strip()
    n_desc = _txt(new_description).strip()
    n_loc = _txt(new_location).strip()
    n_add = _txt(add_to_description).strip()
    ignored = []
    if _txt(description).strip():
        ignored.append("description")
    if _txt(location).strip():
        ignored.append("location")

    def _fail(text):
        return {
            "status": "error", "op": "edit",
            "error": f"{text} Nothing was changed.",
            "elapsed_ms": _elapsed(t_start),
        }

    if not (ns_dt or ne_dt or ns_d or n_summary or n_desc or n_loc or n_add):
        sent = ""
        if ignored:
            verb = "is a create-only field and is" if len(ignored) == 1 else "are create-only fields and are"
            sent = f" The {' and '.join(ignored)} sent {verb} ignored in an edit."
        return _fail(
            "No new value was given." + sent + " Put each change in new_summary, "
            "new_start_date_time, new_end_date_time, new_start_date, new_location, "
            "add_to_description or new_description; in an edit, summary and the dates "
            "only find the event (a field can't be cleared by voice)."
        )

    # ── Find the event: its current details are needed before anything changes ──
    original, occ, rid, _mains, problem = await _resolve_target(
        "edit", cal_entity, summary, day, event_uid, rid, False,
    )
    if problem:
        problem["elapsed_ms"] = _elapsed(t_start)
        return problem
    event_uid = original.get("uid") or event_uid

    repeating = (
        bool(original.get("recurrence_id") or original.get("rrule"))
        or len(occ) > 1
    )
    if repeating and not rid:
        return {
            "status": "error", "op": "edit",
            "error": (
                "This is a repeating event, but the calendar gave no id for this "
                "occurrence, so it can't be changed on its own. Nothing was changed."
            ),
            "elapsed_ms": _elapsed(t_start),
        }

    # ── Original fields ──
    orig_summary = original.get("summary") or ""
    orig_start = original.get("start") or ""
    orig_end = original.get("end") or ""
    orig_desc = original.get("description") or ""
    orig_loc = original.get("location") or ""

    # Was the original all-day, and for how many days? (An edit must not
    # shrink a multi-day all-day event to one day.)
    orig_all_day = "T" not in orig_start if orig_start else False
    orig_days = 1
    if orig_all_day and orig_end:
        try:
            span = (
                datetime.strptime(orig_end[:10], "%Y-%m-%d")
                - datetime.strptime(orig_start[:10], "%Y-%m-%d")
            ).days
            if span >= 1:
                orig_days = span
        except ValueError:
            pass

    # A bare date in new_start_date_time means "that day" (like new_start_date).
    if ns_dt and len(ns_dt) <= 10 and _norm_date(ns_dt):
        if ns_d and _norm_date(ns_d) != _norm_date(ns_dt):
            return _fail("Got two different new dates.")
        ns_d, ns_dt = ns_dt, ""
    if ns_d and ns_dt:
        return _fail("Give either a new day (new_start_date) or a new start time (new_start_date_time), not both.")

    # ── Voice never removes description text ──
    if n_desc and orig_desc and _norm_ws(orig_desc) not in _norm_ws(n_desc):
        return {
            "status": "error", "op": "edit",
            "error": (
                "new_description would remove text from the event's current description "
                "(in current_description). Voice edits can add to a description but not "
                "remove or reword it: to add a line, use add_to_description; to reword or "
                "remove notes, the user can edit the event in the calendar app. Nothing was changed."
            ),
            "current_description": orig_desc,
            "elapsed_ms": _elapsed(t_start),
        }

    # ── Is there anything to change at all? ──
    o_start_cmp = None if orig_all_day else _parse_when(orig_start)
    o_end_cmp = None if orig_all_day else _parse_when(orig_end)
    start_moves = bool(ns_dt) and not (
        o_start_cmp is not None and _parse_when(ns_dt) == o_start_cmp
    )
    end_moves = bool(ne_dt) and not (
        o_end_cmp is not None and _parse_when(ne_dt) == o_end_cmp
    )
    day_moves = bool(ns_d) and _norm_date(ns_d) != (orig_start[:10] if orig_start else "")
    if not (
        (n_summary and n_summary != orig_summary)
        or (n_desc and n_desc != orig_desc)
        or (n_loc and n_loc != orig_loc)
        or n_add
        or start_moves or end_moves or day_moves
    ):
        given = []
        if n_summary:
            given.append("title")
        if ns_d:
            given.append("date")
        if ns_dt:
            given.append("start time")
        if ne_dt:
            given.append("end time")
        if n_desc:
            given.append("description")
        if n_loc:
            given.append("location")
        listed = given[0] if len(given) == 1 else ", ".join(given[:-1]) + " and " + given[-1]
        return _fail(f"Nothing to change: the event already has that {listed}.")

    merged_summary = n_summary or orig_summary
    merged_desc = n_desc or orig_desc
    if n_add:
        merged_desc = (merged_desc + "\n" + n_add) if merged_desc else n_add
    merged_loc = n_loc or orig_loc
    notes = ""
    if n_add:
        notes = "added to"
    elif n_desc and n_desc != orig_desc:
        notes = "updated"

    create_data = {
        "entity_id": cal_entity,
        "summary": merged_summary,
    }
    if merged_desc:
        create_data["description"] = merged_desc
    if merged_loc:
        create_data["location"] = merged_loc

    def _bad_time(value):
        return _fail(f"Times must look like YYYY-MM-DD HH:MM (got '{value}').")

    o_start = None if orig_all_day else _parse_when(orig_start)
    o_end = None if orig_all_day else _parse_when(orig_end)
    if o_start is not None and o_end is not None and o_end > o_start:
        orig_duration = o_end - o_start
    else:
        orig_duration = timedelta(minutes=_helper_int(
            "input_number.ai_calendar_default_event_duration", 60,
        ))

    if ns_d:
        n_day = _norm_date(ns_d)
        if not n_day:
            return _fail(f"Dates must be YYYY-MM-DD (got '{ns_d}').")
        if orig_all_day or o_start is None:
            # All-day stays all-day and keeps its number of days
            create_data["start_date"] = n_day
            create_data["end_date"] = (
                datetime.strptime(n_day, "%Y-%m-%d") + timedelta(days=orig_days)
            ).strftime("%Y-%m-%d")
        else:
            # A timed event moves to that day at the same time, same length
            n_start = datetime.combine(datetime.strptime(n_day, "%Y-%m-%d").date(), o_start.time())
            if ne_dt:
                n_end = _parse_when(ne_dt)
                if n_end is None:
                    return _bad_time(ne_dt)
            else:
                n_end = n_start + orig_duration
            create_data["start_date_time"] = n_start.strftime("%Y-%m-%d %H:%M:%S")
            create_data["end_date_time"] = n_end.strftime("%Y-%m-%d %H:%M:%S")
    elif ns_dt:
        n_start = _parse_when(ns_dt)
        if n_start is None:
            return _bad_time(ns_dt)
        if orig_all_day:
            if n_start.hour == 0 and n_start.minute == 0 and not ne_dt:
                # "Move it to <day> 00:00" on an all-day event = move the days
                create_data["start_date"] = n_start.strftime("%Y-%m-%d")
                create_data["end_date"] = (n_start + timedelta(days=orig_days)).strftime("%Y-%m-%d")
            else:
                return _fail(
                    "This is an all-day event; to move it give the new day "
                    "(new_start_date). Turning it into a timed event isn't supported by voice."
                )
        else:
            if ne_dt:
                n_end = _parse_when(ne_dt)
                if n_end is None:
                    return _bad_time(ne_dt)
            else:
                n_end = n_start + orig_duration
            create_data["start_date_time"] = n_start.strftime("%Y-%m-%d %H:%M:%S")
            create_data["end_date_time"] = n_end.strftime("%Y-%m-%d %H:%M:%S")
    elif ne_dt:
        # Only the end time changes
        if orig_all_day or o_start is None:
            return _fail("An all-day event has no end time to change; give a new day instead.")
        n_end = _parse_when(ne_dt)
        if n_end is None:
            return _bad_time(ne_dt)
        create_data["start_date_time"] = o_start.strftime("%Y-%m-%d %H:%M:%S")
        create_data["end_date_time"] = n_end.strftime("%Y-%m-%d %H:%M:%S")
    elif orig_all_day:
        # Keep original all-day dates
        create_data["start_date"] = orig_start[:10]
        try:
            end_day = datetime.strptime(orig_start[:10], "%Y-%m-%d") + timedelta(days=orig_days)
            create_data["end_date"] = end_day.strftime("%Y-%m-%d")
        except ValueError:
            create_data["end_date"] = orig_end[:10] if orig_end else orig_start[:10]
    else:
        # Keep original timed dates
        if orig_start:
            create_data["start_date_time"] = orig_start
        if orig_end:
            create_data["end_date_time"] = orig_end

    if "start_date" not in create_data and "start_date_time" not in create_data:
        return _fail("Not enough details to rebuild the event (no start time).")

    # ── 1) Save the updated event first: if this fails, nothing has changed ──
    new_day = _copy_day(create_data)
    before, err = await _day_events(cal_entity, new_day)
    if err:
        return _fail(f"Couldn't read the calendar before saving ({err.get('error', '')}).")
    before_keys = [_ev_key(e) for e in before]
    try:
        calendar.create_event(blocking=True, **create_data)  # noqa: F821
    except Exception as exc:
        log.error(f"cal_edit: create step failed, original kept: {exc}")  # noqa: F821
        return {
            "status": "error", "op": "edit",
            "error": f"Couldn't save the change ({exc}). The original event is unchanged.",
            "elapsed_ms": _elapsed(t_start),
        }
    # The calendar can drop a create without an error (an unavailable entity):
    # only go on once the new copy is really there.
    after, err = await _day_events(cal_entity, new_day)
    copy, several = (None, False) if err else _pick_copy(after, before_keys, create_data)
    if copy is None:
        log.error(f"cal_edit: the new copy of '{orig_summary}' is not on the calendar; original kept")  # noqa: F821
        return {
            "status": "error", "op": "edit",
            "error": (
                "The calendar didn't show the saved change (it may not be reachable right "
                "now), so the original was kept and nothing was deleted. If a copy shows up "
                "later the calendar will have both; check before trying again."
            ),
            "elapsed_ms": _elapsed(t_start),
        }
    new_uid = "" if several else (copy.get("uid") or "")

    # ── 2) Then remove the original (only this occurrence of a repeating event) ──
    delete_data = {"entity_id": cal_entity, "uid": event_uid}
    if repeating:
        delete_data["recurrence_id"] = rid
    expected = [o for o in occ if _occ_key(o) == _occ_key(original)] or [original]
    kind, problem_text = await _delete_and_check(cal_entity, delete_data, expected, occ, event_uid, day)
    if kind:
        original_ref = f"uid {event_uid}" + (f" and recurrence_id {rid}" if rid else "")
        if kind == "refused":
            what = f"Removing the original failed: {problem_text} The calendar may now show both."
        else:
            what = f"Removing the original went wrong: {problem_text}"
        return {
            "status": "error", "op": "edit",
            "error": (
                (f"The updated event was saved as uid {new_uid} (keep that one). " if new_uid else
                 "The updated event was saved (the calendar shows more than one copy at that time). ")
                + f"{what} "
                f"Don't repeat the edit; if the original is still there, delete it with "
                f"{original_ref}, summary '{orig_summary}' and no start_date."
            ),
            "saved_copy_uid": new_uid,
            "original_uid": event_uid,
            "original_recurrence_id": rid,
            "elapsed_ms": _elapsed(t_start),
        }

    # ── Refresh L2/L1 ──
    try:
        await _promote_internal(False, True)
    except Exception as exc:
        log.warning(f"cal_edit: post-edit promote failed: {exc}")  # noqa: F821

    start_field = (
        create_data.get("start_date", "")
        or create_data.get("start_date_time", "")
    )
    end_field = (
        create_data.get("end_date", "")
        or create_data.get("end_date_time", "")
    )

    last_day = ""
    if "start_date" in create_data and create_data.get("end_date"):
        last_day = (
            datetime.strptime(create_data["end_date"], "%Y-%m-%d") - timedelta(days=1)
        ).strftime("%Y-%m-%d")

    ok_result = {
        "status": "ok",
        "op": "edit",
        "original_summary": orig_summary,
        "original_start": orig_start,
        "summary": merged_summary,
        "uid": new_uid,
        "start": start_field,
        "calendar": cal_entity,
        "note": (
            "Saved as a new copy of the event with a new uid (use it for any follow-up): "
            "if it had guests, reminders or a video-call link, those were not copied."
        ),
        "elapsed_ms": _elapsed(t_start),
    }
    if last_day:
        # all-day: the calendar's end date is exclusive, so give the last day
        ok_result["last_day"] = last_day
    else:
        ok_result["end"] = end_field
    if several:
        ok_result["note"] += (
            f" The calendar shows more than one '{merged_summary}' at that time, so no uid "
            "is given: search by title and date before acting on it."
        )
    if n_loc and n_loc != orig_loc:
        ok_result["location"] = merged_loc
    if notes:
        ok_result["notes"] = notes
    if repeating:
        ok_result["note"] += (
            " Only this occurrence changed; it is now a separate event, so a later delete "
            "of the series won't remove it."
        )
    if ignored:
        verb = "was" if len(ignored) == 1 else "were"
        ok_result["note"] += (
            f" The {' and '.join(ignored)} sent {verb} ignored (create-only; in an edit use "
            "new_location, add_to_description or new_description)."
        )

    log.info(  # noqa: F821
        f"cal_edit: '{orig_summary}' → '{merged_summary}' "
        f"start={start_field} cal={cal_entity} {ok_result['elapsed_ms']}ms"
    )
    _set_result("ok", **ok_result)
    return ok_result


# ── Services ─────────────────────────────────────────────────────────────────

@service(supports_response="only")  # noqa: F821
async def calendar_promote_now(force: bool = False):
    """
    yaml
    name: Calendar Promote Now
    description: >-
      Promote Google Calendar events to L2 memory. Fetches today + tomorrow
      events from Google Calendar (plus holidays and birthdays), formats them
      for agent consumption, writes to L2 memory and updates L1 input_text
      helpers. Called automatically at midnight and on calendar state changes.
      Use force=true for on-demand refresh bypassing cache.
    fields:
      force:
        name: Force
        description: Bypass cache and kill switch — force a fresh promotion.
        default: false
        selector:
          boolean:
    """
    t_start = time.monotonic()
    test_mode = _check_test_mode()

    result = await _promote_internal(test_mode, bool(force))

    elapsed = round((time.monotonic() - t_start) * 1000, 1)
    result["elapsed_ms"] = elapsed

    sensor_state = "test" if test_mode else result.get("status", "ok")
    _set_result(sensor_state, **result)

    if result.get("skipped"):
        log.info(  # noqa: F821
            f"cal_promote: skipped ({result.get('reason', '')}) {elapsed}ms"
        )
    else:
        log.info(  # noqa: F821
            f"cal_promote: promoted today={result.get('today_events', 0)} "
            f"tomorrow={result.get('tomorrow_events', 0)} "
            f"stale={result.get('stale', False)} "
            f"{elapsed}ms{' [TEST]' if test_mode else ''}"
        )

    return result


# ── Startup ──────────────────────────────────────────────────────────────────

@time_trigger("startup")  # noqa: F821
async def calendar_promote_startup():
    """Initialize status sensor and run initial promotion."""
    # Wait for SMB mount + force re-read of entity_config.yaml
    task.sleep(10)  # noqa: F821
    await asyncio.to_thread(reload_entity_config)

    _ensure_result_entity_name(force=True)
    _set_result("idle", op="startup")

    # Register calendar triggers dynamically from config
    global _calendar_triggers
    main_cal = _get_calendar_entities()[0]
    _calendar_triggers = [_calendar_trigger_factory(main_cal)]
    log.info(f"calendar_promote: registered {len(_calendar_triggers)} calendar triggers")  # noqa: F821

    log.info("calendar_promote.py loaded — running initial promotion")  # noqa: F821

    # Initial promotion — calendar entities should be loaded by now
    await calendar_promote_now(force=True)


# ── Midnight Sync ────────────────────────────────────────────────────────────

@time_trigger("cron(5 0 * * *)")  # noqa: F821
async def calendar_promote_midnight():
    """Midnight sync — clear cache and refresh today + tomorrow data."""
    global _promote_cache
    _promote_cache = {}  # Clear cache for new day
    log.info("cal_promote: midnight sync triggered")  # noqa: F821
    await calendar_promote_now(force=True)


# ── Calendar State Change ────────────────────────────────────────────────────

def _calendar_trigger_factory(entity_id):
    """Create @state_trigger for a calendar entity (state + .message attribute)."""
    @state_trigger(entity_id, f"{entity_id}.message")  # noqa: F821
    async def _trig(**kwargs):
        await _on_calendar_state_changed(**kwargs)
    return _trig


async def _on_calendar_state_changed(**kwargs):
    """Re-promote when calendar entity state or next-event changes.

    Cache debounces rapid-fire triggers (5 min TTL).
    """
    log.info("cal_promote: calendar state change detected")  # noqa: F821
    await calendar_promote_now(force=False)
