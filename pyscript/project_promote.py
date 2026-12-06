"""Project Promotion Engine — Project Awareness for Voice Agents.

Reads /config/projects/*.md files with YAML frontmatter, filters by status
(active/blocked), and promotes project data to L2 memory keys and L1 sensors
(state.set) for hot context injection. Supports optional LLM-generated
summaries cached by body hash. Tracks each project's status between syncs and
fires ai_project_status_changed when one changes.
"""
import os
import time
from datetime import datetime
from typing import Any

from shared_utils import build_result_entity_name

# =============================================================================
# Project Promotion Engine — Project Awareness for Voice Agents
# =============================================================================
# Promotes project data from /config/projects/*.md files to L2 memory and
# L1 sensors (state.set) for hot context injection.
#
# Services:
#   pyscript.project_promote_now (supports_response="optional")
#     On-demand project promotion. Reads markdown files with YAML frontmatter,
#     filters active/blocked projects, writes to L2 memory, updates L1 sensors.
#     Called by the project_sync blueprint (periodic, manual, startup), the AI
#     dashboard's Promote Now button, and this module's startup + 30-min cron.
#     Returns a result dict when the caller asks for a response.
#
# Key design:
#   - Source of truth: /config/projects/*.md with YAML frontmatter
#   - L2 keys: project:{filename-slug} (memory.py stores it as project_{slug})
#   - L1 sensors: sensor.ai_project_hot_context_line,
#     sensor.ai_active_projects_summary (full text in the full_text attribute)
#   - Stale flag: sensor.ai_project_data_stale (on after a scan failure)
#   - Last sync: sensor.ai_project_last_sync
#   - Promote cache: 5 min TTL to debounce rapid triggers
#   - In-flight guard: a non-forced call while a promotion runs is skipped
#   - Status tracking: each project's status is compared with the last sync;
#     a change fires ai_project_status_changed (slug, name, old_status,
#     new_status). Last-seen statuses survive restarts in
#     /config/pyscript/project_status_state.json (runtime state, not shipped).
#   - Optional LLM summary: auto_summary: true in frontmatter triggers
#     pyscript.llm_task_call to generate summary from body
#   - Test mode: log-only (no L2/sensor writes, no status events)
#
# Dependencies:
#   - pyscript/memory.py (L2: memory_set, memory_search)
#   - packages/ai_project_tracking.yaml (helpers)
#   - packages/ai_test_harness.yaml (test mode toggle)
#
# Deployed: 2026-03-11
# Updated:  2026-12-06 — status-change event + state file, response-optional
#           service, in-flight guard, dead _update_helper() removed
# =============================================================================

PROJECT_DIR = "/config/projects"
RESULT_ENTITY = "sensor.ai_project_promotion_status"
PROMOTE_CACHE_TTL = 300  # 5 min — debounce rapid triggers

# Statuses to promote (skip paused/done/archived)
PROMOTABLE_STATUSES = {"active", "blocked"}

# Priority sort order for hot context line
PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}

# Status tracking: last-seen statuses (slug -> status) persist here, and a
# change between syncs fires STATUS_EVENT.
STATUS_STATE_PATH = "/config/pyscript/project_status_state.json"
STATUS_EVENT = "ai_project_status_changed"

# ── Module-Level State ───────────────────────────────────────────────────────

_promote_cache: dict[str, Any] = {}
result_entity_name: dict[str, str] = {}
_consecutive_failures: int = 0
_FAILURE_NOTIFY_THRESHOLD: int = 3
# Cache of auto-generated summaries keyed by slug → (body_hash, summary)
_auto_summary_cache: dict[str, tuple] = {}

# Status tracking. _status_state is slug -> status, or None while there is no
# usable saved state. It is REPLACED, never mutated in place: a writer thread
# may be serializing the previous dict.
_status_state = None
_status_loaded: bool = False
_status_scan_seq: int = 0      # numbers each scan
_status_applied_seq: int = 0   # newest scan whose statuses were applied
_status_dirty: bool = False    # in-memory state not yet saved
_status_writer_active: bool = False
# Non-forced calls skip while a promotion runs (the 30-min cron and the
# project_sync blueprint often fire in the same second).
_promote_in_flight: int = 0


# ── Entity Name Helpers (standard pattern) ───────────────────────────────────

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
def _parse_frontmatter(content: str) -> tuple:
    """Parse YAML frontmatter from markdown content.

    Returns (metadata_dict, body_text). Frontmatter is delimited by --- lines.
    Simple key: value parsing — no external YAML lib needed.
    """
    if not content or not content.strip().startswith("---"):
        return ({}, content or "")

    lines = content.split("\n")
    # Find closing ---
    end_idx = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break

    if end_idx < 0:
        return ({}, content)

    # Parse frontmatter lines
    meta = {}
    for line in lines[1:end_idx]:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower()
        val = val.strip()
        # Strip surrounding quotes
        if len(val) >= 2 and val[0] in ('"', "'") and val[-1] == val[0]:
            val = val[1:-1]
        # Type coercion for known fields
        if key == "auto_summary":
            val = val.lower() in ("true", "yes", "1", "on")
        meta[key] = val

    body = "\n".join(lines[end_idx + 1:]).strip()
    return (meta, body)


@pyscript_compile  # noqa: F821
def _slug_from_filename(filename: str) -> str:
    """Derive slug from filename: strip .md, lowercase."""
    if filename.lower().endswith(".md"):
        filename = filename[:-3]
    return filename.lower().strip()


@pyscript_compile  # noqa: F821
def _format_l2_value(meta: dict, body: str, summary_text: str = "") -> str:
    """Format project data for L2 storage.

    Format: Name | Status: active | Priority: high | Summary: ... | Next: ... | Due: ...
    """
    name = meta.get("name", meta.get("_slug", "Unknown"))
    parts = [name]
    parts.append(f"Status: {meta.get('status', 'unknown')}")
    parts.append(f"Priority: {meta.get('priority', 'medium')}")

    summary = summary_text or meta.get("summary", "")
    if summary:
        parts.append(f"Summary: {summary}")

    next_action = meta.get("next_action", "")
    if next_action:
        parts.append(f"Next: {next_action}")

    due = meta.get("due_date", "")
    if due:
        parts.append(f"Due: {due}")

    # Include body in L2 for semantic search (truncated)
    if body and len(body) > 10:
        truncated = body[:500] if len(body) > 500 else body
        parts.append(f"Detail: {truncated}")

    return " | ".join(parts)


@pyscript_compile  # noqa: F821
def _format_hot_context_entry(meta: dict, summary_text: str = "") -> str:
    """Format a single project for the hot context line.

    Format: "Bathroom Reno (blocked — waiting on tiles)"
    """
    name = meta.get("name", meta.get("_slug", "Unknown"))
    status = meta.get("status", "active")
    next_action = meta.get("next_action", "")
    summary = summary_text or meta.get("summary", "")

    if status == "blocked" and next_action:
        return f"{name} (blocked — {next_action})"
    elif next_action:
        return f"{name} ({status} — {next_action})"
    elif summary:
        return f"{name} ({status} — {summary})"
    return f"{name} ({status})"


@pyscript_compile  # noqa: F821
def _build_hot_context_line(projects: list, limit: int = 5) -> str:
    """Build the hot context line from sorted projects.

    projects: list of (meta, summary_text) tuples, pre-sorted by priority.
    No truncation — full text stored in sensor attribute.
    """
    entries = []
    for meta, summary_text in projects[:limit]:
        entries.append(_format_hot_context_entry(meta, summary_text))

    return ", ".join(entries)


@pyscript_compile  # noqa: F821
def _build_summary_line(projects: list) -> str:
    """Build the active projects summary (counts + high-priority names).

    Format: "8 active, 2 blocked. High: Bathroom Reno, HA Voice v3"
    """
    active_count = 0
    blocked_count = 0
    high_names = []

    for meta, _ in projects:
        status = meta.get("status", "active")
        if status == "active":
            active_count += 1
        elif status == "blocked":
            blocked_count += 1

        if meta.get("priority") == "high":
            high_names.append(meta.get("name", meta.get("_slug", "?")))

    parts = []
    if active_count:
        parts.append(f"{active_count} active")
    if blocked_count:
        parts.append(f"{blocked_count} blocked")

    line = ", ".join(parts) if parts else "No active projects"

    if high_names:
        line += ". High: " + ", ".join(high_names[:5])

    if len(line) > 250:
        line = line[:247] + "..."
    return line


@pyscript_compile  # noqa: F821
def _diff_statuses(previous, current, names, carry) -> tuple:
    """Compare last-seen project statuses with this scan.

    previous: slug -> status from the last applied scan, or None when there is
              no usable saved state (then this scan is only a baseline).
    current:  slug -> status for files whose frontmatter parsed this scan.
    names:    slug -> display name, for the event payload.
    carry:    slugs whose file failed to read or parse, or is ambiguous; they
              keep their previous status instead of looking deleted.
    Returns (changes, new_state). New, deleted and renamed projects produce no
    change. An empty scan keeps the previous state, so a folder caught
    mid-write can't wipe it.
    """
    if previous is None:
        return ([], dict(current))
    if not current and not carry:
        return ([], dict(previous))
    new_state = dict(current)
    for slug in carry:
        if slug in previous and slug not in new_state:
            new_state[slug] = previous[slug]
    changes = []
    for slug in sorted(current):
        old = previous.get(slug)
        if old is not None and old != current[slug]:
            changes.append({
                "slug": slug,
                "name": names.get(slug, slug),
                "old_status": old,
                "new_status": current[slug],
            })
    return (changes, new_state)


@pyscript_executor  # noqa: F821
def _scan_project_files(directory: str) -> tuple:
    """Scan directory for .md files and return their contents.

    Runs via task.executor() — has access to open(), os.*, etc.
    Returns (projects_raw, error_msg, failed_fnames): projects_raw is a list
    of (filename, content) tuples; error_msg is None on success; failed_fnames
    lists .md files that could not be read (status tracking keeps their last
    status instead of treating them as deleted).
    """
    projects_raw = []
    failed = []
    try:
        if not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
            return ([], None, [])

        for fname in os.listdir(directory):
            if not fname.lower().endswith(".md"):
                continue
            fpath = os.path.join(directory, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    content = f.read()
                projects_raw.append((fname, content))
            except Exception:
                failed.append(fname)  # partial failure: skip this file
    except Exception as exc:
        return ([], str(exc), [])

    return (projects_raw, None, failed)


@pyscript_compile  # noqa: F821
def _simple_hash(text: str) -> str:
    """Simple hash for change detection (no crypto needed)."""
    h = 0
    for ch in text:
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    return hex(h)


@pyscript_executor  # noqa: F821
def _read_status_state(path: str) -> tuple:
    """Read the saved project statuses. Never raises.

    Returns (statuses, note). statuses is a dict slug -> status, or None when
    there is no usable saved state (missing, unreadable, corrupt or wrong
    shape); note says why ("" when the file was read fine).
    """
    import json as _json
    import os as _os

    if not _os.path.exists(path):
        return (None, "missing")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = _json.load(f)
    except Exception as exc:
        return (None, f"unreadable: {exc}")
    statuses = data.get("statuses") if isinstance(data, dict) else None
    if not isinstance(statuses, dict):
        return (None, "wrong shape")
    clean = {}
    for slug, status in statuses.items():
        if isinstance(slug, str) and isinstance(status, str):
            clean[slug] = status
    return (clean, "")


@pyscript_executor  # noqa: F821
def _write_status_state(path: str, statuses: dict, saved_at: str) -> str:
    """Write the project statuses atomically. Never raises.

    A unique temp file per write (two writers must never share one), fsync,
    then os.replace. Returns "" on success or the error text.
    """
    import json as _json
    import os as _os
    import tempfile as _tempfile

    tmp = None
    try:
        fd, tmp = _tempfile.mkstemp(
            dir=_os.path.dirname(path) or ".",
            prefix=".project_status_", suffix=".tmp",
        )
        with _os.fdopen(fd, "w", encoding="utf-8") as f:
            _json.dump(
                {"version": 1, "saved_at": saved_at, "statuses": statuses},
                f, indent=1, sort_keys=True,
            )
            f.flush()
            _os.fsync(f.fileno())
        _os.replace(tmp, path)
        return ""
    except Exception as exc:
        if tmp:
            try:
                _os.unlink(tmp)
            except Exception:
                pass
        return str(exc) or exc.__class__.__name__


# ── L2 Memory Helper ────────────────────────────────────────────────────────

async def _l2_set(
    key: str, value: str, tags: str,
    scope: str = "user", expiration_days: int = 7,
) -> bool:
    """Write entry to L2 via memory_set. Returns True on success."""
    try:
        result = pyscript.memory_set(  # noqa: F821
            key=key, value=value, scope=scope,
            expiration_days=expiration_days,
            tags=tags, force_new=True,
        )
        resp = await result
        return resp is not None and resp.get("status") == "ok"
    except Exception as exc:
        log.warning(f"project_promote: L2 set failed key={key}: {exc}")  # noqa: F821
        return False


# ── LLM Summary Helper ──────────────────────────────────────────────────────

async def _generate_llm_summary(slug: str, body: str) -> str:
    """Generate a 1-2 sentence summary of a project body via LLM.

    Caches by body hash to avoid re-summarizing unchanged content.
    Returns empty string on failure (fallback to manual summary).
    """
    global _auto_summary_cache

    body_hash = _simple_hash(body)

    # Check cache
    cached = _auto_summary_cache.get(slug)
    if cached and cached[0] == body_hash:
        return cached[1]

    try:
        # No instance: llm_task_call uses the household task instance.
        result = pyscript.llm_task_call(  # noqa: F821
            prompt=(
                "Summarize this project in 1-2 concise sentences for a voice "
                "assistant context line. Focus on current status and next steps. "
                "No markdown, no bullet points.\n\n" + body[:1500]
            ),
        )
        resp = await result
        if resp and isinstance(resp, dict) and resp.get("status") == "ok":
            summary = resp.get("response_text", "") or ""
            if summary:
                summary = summary.strip()[:200]
                _auto_summary_cache[slug] = (body_hash, summary)
                return summary
    except Exception as exc:
        log.warning(f"project_promote: LLM summary failed for {slug}: {exc}")  # noqa: F821

    return ""


# ── HA State Updates ─────────────────────────────────────────────────────────

def _set_stale_flag(stale: bool) -> None:
    """Set or clear the project data stale flag."""
    try:
        state.set(  # noqa: F821
            "sensor.ai_project_data_stale", "on" if stale else "off",
            new_attributes={
                "icon": "mdi:clipboard-alert",
                "friendly_name": "AI Project Data Stale",
            },
        )
    except Exception as exc:
        log.warning(f"project_promote: stale flag failed: {exc}")  # noqa: F821


def _update_last_sync() -> None:
    """Update last sync timestamp."""
    try:
        now_iso = datetime.now().isoformat(timespec="seconds")
        state.set(  # noqa: F821
            "sensor.ai_project_last_sync", now_iso,
            new_attributes={
                "icon": "mdi:clock-check",
                "friendly_name": "AI Project Last Sync",
            },
        )
    except Exception as exc:
        log.warning(f"project_promote: last sync failed: {exc}")  # noqa: F821


# ── Status Tracking ──────────────────────────────────────────────────────────

async def _ensure_status_loaded() -> None:
    """Load the saved project statuses once, lazily, from the first promote.

    Not loaded in the startup handler: after a reload the service can run
    before a startup-time read would finish. The flag is checked again after
    the read, because another call may have loaded (and moved on) meanwhile.
    """
    global _status_state, _status_loaded
    if _status_loaded:
        return
    try:
        statuses, note = _read_status_state(STATUS_STATE_PATH)
    except Exception as exc:  # executor not registered (AP-68): never fail the sync
        statuses, note = None, f"read failed: {exc}"
    if _status_loaded:
        return
    if statuses is None and note != "missing":
        log.warning(  # noqa: F821
            f"project_promote: saved project statuses unusable ({note}); "
            f"this sync saves a new baseline and fires no status events"
        )
    _status_state = statuses
    _status_loaded = True


async def _persist_status_state() -> None:
    """Save _status_state; one writer at a time, the newest state wins.

    Marks the state unsaved first. If a write is already running, that
    writer's loop picks the newest state up. A failed write keeps the
    in-memory state marked unsaved, so the next promote retries.
    """
    global _status_dirty, _status_writer_active
    _status_dirty = True
    if _status_writer_active:
        return
    _status_writer_active = True
    try:
        while _status_dirty:
            _status_dirty = False
            try:
                err = _write_status_state(
                    STATUS_STATE_PATH, _status_state,
                    datetime.now().isoformat(timespec="seconds"),
                )
            except Exception as exc:  # executor not registered (AP-68)
                err = f"write failed: {exc}"
            if err:
                _status_dirty = True
                log.warning(  # noqa: F821
                    f"project_promote: project statuses not saved ({err}); "
                    f"retrying on the next sync"
                )
                break
    finally:
        _status_writer_active = False


# ── Core Promotion Logic ─────────────────────────────────────────────────────

async def _promote_internal(test_mode: bool, force: bool) -> dict:
    """Core promotion logic.

    Scans project files, parses frontmatter, filters active/blocked,
    writes L2 + L1, and fires status-change events.
    """
    global _promote_cache, _consecutive_failures, _status_state
    global _status_scan_seq, _status_applied_seq

    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")

    # ── Cache check (debounce rapid triggers) ──
    if (not force
            and not test_mode
            and _promote_cache.get("date") == today_str
            and (time.time() - _promote_cache.get("fetched_at", 0))
                < PROMOTE_CACHE_TTL):
        return {
            "status": "ok", "op": "promote",
            "skipped": True, "reason": "cache_valid",
        }

    # ── Kill switch ──
    try:
        enabled = str(
            state.get("input_boolean.ai_project_tracking_enabled")  # noqa: F821
            or "on"
        ).lower()
    except NameError:
        enabled = "on"

    if enabled == "off" and not force:
        return {
            "status": "ok", "op": "promote",
            "skipped": True, "reason": "disabled",
        }

    # ── Hot context limit ──
    try:
        hot_limit = int(float(
            state.get("input_number.ai_project_hot_context_limit") or 5  # noqa: F821
        ))
    except (TypeError, ValueError, NameError):
        hot_limit = 5

    # ── Status tracking: load saved statuses once, number this scan ──
    await _ensure_status_loaded()
    _status_scan_seq += 1
    my_seq = _status_scan_seq

    # ── Scan project files (via task.executor — pyscript sandboxes open/os) ──
    scan_failed = False
    projects_raw = []
    failed_fnames = []

    try:
        projects_raw, scan_error, failed_fnames = _scan_project_files(PROJECT_DIR)
        if scan_error:
            scan_failed = True
            log.warning(  # noqa: F821
                f"project_promote: directory scan failed: {scan_error}"
            )
    except Exception as exc:
        scan_failed = True
        log.warning(f"project_promote: directory scan failed: {exc}")  # noqa: F821

    # ── Handle scan failure ──
    if scan_failed:
        _consecutive_failures += 1
        _set_stale_flag(True)
        log.warning(  # noqa: F821
            f"project_promote: scan failed — stale flag set "
            f"(failures={_consecutive_failures})"
        )
        if _consecutive_failures >= _FAILURE_NOTIFY_THRESHOLD:
            try:
                await service.call(  # noqa: F821
                    "persistent_notification", "create",
                    title="Project Tracking: Repeated Failures",
                    message=(
                        f"Project file scan has failed {_consecutive_failures} "
                        f"consecutive times. Check {PROJECT_DIR} is accessible."
                    ),
                    notification_id="ai_project_scan_failure",
                )
            except Exception:
                pass
        return {
            "status": "ok", "op": "promote",
            "scan_failed": True, "stale": True,
            "consecutive_failures": _consecutive_failures,
        }

    # ── Reset failure counter on success ──
    if _consecutive_failures > 0:
        _consecutive_failures = 0
        try:
            await service.call(  # noqa: F821
                "persistent_notification", "dismiss",
                notification_id="ai_project_scan_failure",
            )
        except Exception:
            pass

    # ── Parse and filter ──
    promotable = []  # list of (meta, body, slug) for active/blocked projects
    all_parsed = []  # all projects regardless of status
    status_now = {}     # slug -> status, files whose frontmatter parsed
    status_names = {}   # slug -> display name, for status events
    status_carry = []   # slugs that keep their previous status this scan
    slug_counts = {}    # slug -> files mapping to it (Foo.md + foo.md)

    for fname, content in projects_raw:
        slug = _slug_from_filename(fname)
        meta, body = _parse_frontmatter(content)
        fm_ok = bool(meta)  # before _slug is added: {} = no/unclosed frontmatter
        meta["_slug"] = slug

        # Derive name from first H1 or filename
        if "name" not in meta:
            for line in body.split("\n"):
                if line.startswith("# "):
                    meta["name"] = line[2:].strip()
                    break
            if "name" not in meta:
                meta["name"] = slug.replace("-", " ").title()

        status = meta.get("status", "active").lower()
        meta["status"] = status
        meta["priority"] = meta.get("priority", "medium").lower()

        all_parsed.append((meta, body, slug))

        if status in PROMOTABLE_STATUSES:
            promotable.append((meta, body, slug))

        # A file caught half-saved parses as frontmatter-less and would
        # default to "active": keep its last status instead of comparing.
        if fm_ok:
            status_now[slug] = status
            status_names[slug] = meta["name"]
        else:
            status_carry.append(slug)
        slug_counts[slug] = slug_counts.get(slug, 0) + 1

    # ── Status tracking: compare with the last applied scan ──
    for fname in failed_fnames:
        status_carry.append(_slug_from_filename(fname))
    for slug in [s for s in slug_counts if slug_counts[s] > 1]:
        status_now.pop(slug, None)  # ambiguous slug: keep its last status
        status_carry.append(slug)

    status_changes = []
    try:
        if my_seq > _status_applied_seq:
            changes, new_state = _diff_statuses(
                _status_state, status_now, status_names, status_carry
            )
            status_changes = changes
            if test_mode:
                for c in changes:
                    log.info(  # noqa: F821
                        f"project_promote [TEST]: WOULD fire {STATUS_EVENT}: {c}"
                    )
            else:
                # No await from the check above until the state is swapped,
                # so two overlapping syncs can't both fire the same change.
                need_save = new_state != _status_state or _status_dirty
                _status_state = new_state
                _status_applied_seq = my_seq
                for c in changes:
                    event.fire(  # noqa: F821
                        STATUS_EVENT,
                        slug=c["slug"], name=c["name"],
                        old_status=c["old_status"], new_status=c["new_status"],
                    )
                    log.info(  # noqa: F821
                        f"project_promote: status change {c['name']}: "
                        f"{c['old_status']} -> {c['new_status']}"
                    )
                if need_save:
                    await _persist_status_state()
    except Exception as exc:
        log.warning(f"project_promote: status tracking failed: {exc}")  # noqa: F821

    # ── Sort by priority ──
    promotable.sort(
        key=lambda x: (
            PRIORITY_ORDER.get(x[0].get("priority", "medium"), 1),
            x[0].get("name", ""),
        )
    )

    # ── L2 writes + optional LLM summaries ──
    l2_ok_count = 0
    l2_fail_count = 0
    llm_summaries_generated = 0
    # (meta, summary_text) for hot context building
    project_entries = []

    for meta, body, slug in promotable:
        summary_text = ""

        # Optional LLM summary
        if meta.get("auto_summary") is True and body and not test_mode:
            summary_text = await _generate_llm_summary(slug, body)
            if summary_text:
                llm_summaries_generated += 1

        # Fall back to manual summary
        if not summary_text:
            summary_text = meta.get("summary", "")

        project_entries.append((meta, summary_text))

        # Format L2 value
        l2_value = _format_l2_value(meta, body, summary_text)
        l2_tags = (
            f"project {meta.get('category', 'personal')} "
            f"{meta['status']} {meta['priority']}"
        )

        if test_mode:
            log.info(  # noqa: F821
                f"project_promote [TEST]: WOULD write L2 project:{slug} "
                f"({len(l2_value)} chars, tags={l2_tags})"
            )
            l2_ok_count += 1
        else:
            ok = await _l2_set(
                key=f"project:{slug}",
                value=l2_value,
                tags=l2_tags,
                scope="user",
                expiration_days=7,
            )
            if ok:
                l2_ok_count += 1
            else:
                l2_fail_count += 1

    # ── Update L1 helpers ──
    hot_line = _build_hot_context_line(project_entries, hot_limit)
    summary_line = _build_summary_line(project_entries)

    if test_mode:
        log.info(  # noqa: F821
            f"project_promote [TEST]: hot_line: {hot_line}"
        )
        log.info(  # noqa: F821
            f"project_promote [TEST]: summary: {summary_line}"
        )
    else:
        state.set(  # noqa: F821
            "sensor.ai_project_hot_context_line",
            str(hot_line)[:255],
            new_attributes={
                "icon": "mdi:fire",
                "friendly_name": "AI Project Hot Context Line",
                "full_text": str(hot_line),
            },
        )
        state.set(  # noqa: F821
            "sensor.ai_active_projects_summary",
            str(summary_line)[:255],
            new_attributes={
                "icon": "mdi:folder-star",
                "friendly_name": "AI Active Projects Summary",
                "full_text": str(summary_line),
            },
        )
        _update_last_sync()
        _set_stale_flag(False)

    # ── Update cache ──
    _promote_cache = {
        "date": today_str,
        "fetched_at": time.time(),
    }

    return {
        "status": "ok",
        "op": "promote",
        "total_files": len(projects_raw),
        "total_parsed": len(all_parsed),
        "promotable": len(promotable),
        "l2_ok": l2_ok_count,
        "l2_fail": l2_fail_count,
        "llm_summaries": llm_summaries_generated,
        "hot_line": hot_line,
        "summary": summary_line,
        "scan_failed": False,
        "stale": False,
        "test_mode": test_mode,
        "status_changes": status_changes,
    }


# ── Services ─────────────────────────────────────────────────────────────────

@service(supports_response="optional")  # noqa: F821
async def project_promote_now(force: bool = False):
    """
    yaml
    name: Project Promote Now
    description: >-
      Promote project data from /config/projects/*.md files to L2 memory.
      Reads markdown files with YAML frontmatter, filters active/blocked
      projects, writes to L2 memory and updates the L1 sensors for hot
      context injection, and fires ai_project_status_changed when a
      project's status changed since the last sync. Use force=true for an
      on-demand refresh that bypasses the cache and the kill switch.
      Returns a result when the caller asks for a response.
    fields:
      force:
        name: Force
        description: Bypass cache and kill switch — force a fresh promotion.
        default: false
        selector:
          boolean:
    """
    global _promote_in_flight
    t_start = time.monotonic()
    test_mode = _check_test_mode()
    forced = bool(force)

    if _promote_in_flight > 0 and not forced:
        result = {
            "status": "ok", "op": "promote",
            "skipped": True, "reason": "in_flight",
        }
    else:
        _promote_in_flight += 1
        try:
            result = await _promote_internal(test_mode, forced)
        finally:
            _promote_in_flight -= 1

    elapsed = round((time.monotonic() - t_start) * 1000, 1)
    result["elapsed_ms"] = elapsed

    sensor_state = "test" if test_mode else result.get("status", "ok")
    _set_result(sensor_state, **result)

    if result.get("skipped"):
        log.info(  # noqa: F821
            f"project_promote: skipped ({result.get('reason', '')}) {elapsed}ms"
        )
    else:
        log.info(  # noqa: F821
            f"project_promote: promoted {result.get('promotable', 0)} projects "
            f"(l2_ok={result.get('l2_ok', 0)}, "
            f"llm={result.get('llm_summaries', 0)}) "
            f"stale={result.get('stale', False)} "
            f"{elapsed}ms{' [TEST]' if test_mode else ''}"
        )

    return result


# ── Startup ──────────────────────────────────────────────────────────────────

@time_trigger("startup")  # noqa: F821
async def project_promote_startup():
    """Initialize status sensor and run initial promotion."""
    _ensure_result_entity_name(force=True)
    _set_result("idle", op="startup")
    log.info("project_promote.py loaded — running initial promotion")  # noqa: F821

    await project_promote_now(force=True)


# ── Periodic Sync ────────────────────────────────────────────────────────────

@time_trigger("cron(*/30 * * * *)")  # noqa: F821
async def project_promote_periodic():
    """Periodic sync — refresh project data every 30 minutes."""
    log.info("project_promote: periodic sync triggered")  # noqa: F821
    await project_promote_now(force=False)
