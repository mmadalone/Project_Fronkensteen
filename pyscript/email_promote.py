"""Email Priority Filter — Task 18b of Voice Context Architecture.

Filters incoming IMAP emails and promotes only priority messages to L2
memory. Matches sender against known contacts and subject against priority
keywords; urgent matches also trigger TTS announcements via dedup_announce.
Keeps sensor.ai_email_priority_count equal to the unread priority e-mails in
the mailbox. Exposes pyscript.email_promote_process, email_refresh_count and
email_clear_count.
"""
import re
import time
from typing import Any

from shared_utils import (
    build_result_entity_name,
    get_person_config,
    get_person_slugs,
    load_entity_config,
    resolve_active_user,
)

# =============================================================================
# Email Priority Filter — Task 18b of Voice Context Architecture
# =============================================================================
# Filters incoming IMAP emails and promotes only priority messages to L2 memory.
# High-volume inbox filtering: only known contacts and keyword matches get
# through. Everything else is filtered OUT — never promoted.
#
# Services:
#   pyscript.email_promote_process
#     Process an incoming email through priority filter. Called by automation
#     on imap_content event. Checks sender against known contacts, subject
#     against priority keywords. Priority emails → L2 memory + counter.
#     Urgent emails → L2 + TTS announcement via dedup_announce.
#
#   pyscript.email_refresh_count
#     Count the unread priority emails in the mailbox now. Runs by itself after
#     an arriving email, when the IMAP sensor changes, after a restart and
#     after midnight; proactive_briefing.py calls it before a briefing.
#
#   pyscript.email_clear_count
#     Reset priority email counter to zero. Called when user says "I've read
#     my emails". Only emails that arrive later count again.
#
# Key design:
#   - Aggressive filtering: only known contacts + keyword matches promoted
#   - Privacy: sender + subject only — NEVER store email body in L2
#   - User-scoped: all L2 keys include ":{person}:" (per-user)
#   - Identity gate: suppressed entirely when confidence < 70%
#   - Configurable: contacts and keywords in input_text helpers
#   - Test mode: log filter decisions, no L2 writes or TTS
#   - Urgent TTS via dedup_announce: prevents duplicate announcements
#   - Urgent TTS routed through persona LLM for in-character delivery
#
# Dependencies:
#   - pyscript/memory.py (L2: memory_set, memory_get)
#   - pyscript/notification_dedup.py (dedup_announce for urgent TTS)
#   - pyscript/agent_dispatcher.py (agent_dispatch for persona routing)
#   - packages/ai_email_promotion.yaml (helpers + automation trigger)
#   - packages/ai_test_harness.yaml (test mode toggle)
#   - packages/ai_identity.yaml (identity confidence sensors)
#   - packages/ai_llm_budget.yaml (LLM budget gate)
#   - IMAP integration (the sensor named by entity_config.yaml imap_sensor)
#
# Deployed: 2026-03-02 | Pipeline-aware: 2026-03-02
# =============================================================================

RESULT_ENTITY = "sensor.ai_email_promotion_status"
ENTITY_REGISTRY_FILE = "/config/.storage/core.entity_registry"

# Built-in fallback priority keywords (always checked alongside user-defined)
_FALLBACK_PRIORITY_KEYWORDS = [
    "shipping", "delivery", "appointment", "urgent", "invoice",
    "confirmation", "password reset", "security alert", "payment", "receipt",
]

# Fallback urgent keywords (subset of priority — trigger TTS announcement)
_FALLBACK_URGENT_KEYWORDS = [
    "urgent", "security alert", "password reset", "immediate",
]

EMAIL_ANNOUNCE_PROMPT = (
    "Announce this urgent email notification in one or two sentences, "
    "in your personality. Be brief — this is a quick heads-up, not a "
    "conversation. Here is the info: {text}"
)

result_entity_name: dict[str, str] = {}


# ── Helper Utilities ─────────────────────────────────────────────────────────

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


def _get_priority_keywords():
    csv = _helper_str("input_text.ai_email_priority_keywords", "")
    if csv:
        return [k.strip() for k in csv.split(",") if k.strip()]
    return _FALLBACK_PRIORITY_KEYWORDS


def _get_urgent_keywords():
    csv = _helper_str("input_text.ai_email_urgent_keywords", "")
    if csv:
        return [k.strip() for k in csv.split(",") if k.strip()]
    return _FALLBACK_URGENT_KEYWORDS


# ── Entity Name Helpers (standard pattern) ───────────────────────────────────

def _ensure_result_entity_name(force: bool = False) -> None:
    global result_entity_name
    if force or not result_entity_name:
        result_entity_name = build_result_entity_name(RESULT_ENTITY)


def _set_result(state_value: str = "ok", **attrs: Any) -> None:
    _ensure_result_entity_name()
    attrs.update(result_entity_name)
    state.set(RESULT_ENTITY, value=state_value, new_attributes=attrs)  # noqa: F821


def _check_test_mode() -> bool:
    try:
        return str(state.get("input_boolean.ai_test_mode") or "off").lower() == "on"  # noqa: F821
    except NameError:
        return False


# ── Pure-Python Sync Helpers ─────────────────────────────────────────────────

@pyscript_compile  # noqa: F821
def _extract_sender_parts(sender_raw: str) -> tuple:
    """Extract name and email from sender field.

    "John Doe <john@example.com>" → ("John Doe", "john@example.com")
    "<john@example.com>" → ("john", "john@example.com")
    "john@example.com" → ("john", "john@example.com")
    """
    if not sender_raw:
        return ("unknown", "unknown@unknown")

    sender_raw = sender_raw.strip()

    # Pattern: "Name <email>" or "Name" <email>
    match = re.match(r'^"?([^"<]*)"?\s*<([^>]+)>', sender_raw)
    if match:
        name = match.group(1).strip().strip('"')
        email = match.group(2).strip().lower()
        if not name:
            name = email.split("@")[0]
        return (name, email)

    # Pattern: <email>
    match = re.match(r"^<([^>]+)>", sender_raw)
    if match:
        email = match.group(1).strip().lower()
        return (email.split("@")[0], email)

    # Pattern: bare email
    if "@" in sender_raw:
        email = sender_raw.strip().lower()
        return (email.split("@")[0], email)

    return (sender_raw, "unknown@unknown")


@pyscript_compile  # noqa: F821
def _extract_domain(email: str) -> str:
    """Extract domain from email address."""
    if "@" in email:
        return email.split("@", 1)[1].lower()
    return ""


@pyscript_compile  # noqa: F821
def _check_contacts(
    sender_email: str, sender_domain: str, contacts_csv: str,
) -> bool:
    """Check if sender email or domain matches known contacts list.

    contacts_csv is comma-separated. Can contain full emails or domains:
    "mom@gmail.com, amazon.com, boss@work.com"
    """
    if not contacts_csv or not contacts_csv.strip():
        return False

    sender_email_lower = sender_email.lower()
    sender_domain_lower = sender_domain.lower()

    contacts = [c.strip().lower() for c in contacts_csv.split(",") if c.strip()]

    for contact in contacts:
        # Exact email match
        if contact == sender_email_lower:
            return True
        # Domain match (contact is just a domain like "amazon.com")
        if "@" not in contact and contact == sender_domain_lower:
            return True
        # Domain suffix match ("amazon.com" matches "email.amazon.com")
        if "@" not in contact and sender_domain_lower.endswith("." + contact):
            return True

    return False


@pyscript_compile  # noqa: F821
def _check_keywords(
    subject: str, default_kw: list, custom_csv: str,
) -> tuple:
    """Check subject against priority keywords.

    Returns (is_match, matched_keyword).
    Checks built-in defaults + user-defined custom keywords.
    """
    if not subject:
        return (False, "")

    subject_lower = subject.lower()

    # Check built-in keywords
    for kw in default_kw:
        if kw in subject_lower:
            return (True, kw)

    # Check custom keywords from helper
    if custom_csv and custom_csv.strip():
        customs = [c.strip().lower() for c in custom_csv.split(",") if c.strip()]
        for kw in customs:
            if kw in subject_lower:
                return (True, kw)

    return (False, "")


@pyscript_compile  # noqa: F821
def _check_urgent(subject: str, urgent_kw: list) -> tuple:
    """Check if subject contains urgent keywords.

    Returns (is_urgent, matched_keyword).
    """
    if not subject:
        return (False, "")

    subject_lower = subject.lower()

    for kw in urgent_kw:
        if kw in subject_lower:
            return (True, kw)

    return (False, "")


@pyscript_compile  # noqa: F821
def _check_blocked_keywords(subject: str, blocked_csv: str) -> tuple:
    """Check if subject contains any blocked keywords.

    Returns (is_blocked, matched_keyword).
    """
    if not subject or not blocked_csv or not blocked_csv.strip():
        return (False, "")

    subject_lower = subject.lower()
    blocked = [k.strip().lower() for k in blocked_csv.split(",") if k.strip()]

    for kw in blocked:
        if kw in subject_lower:
            return (True, kw)

    return (False, "")


@pyscript_compile  # noqa: F821
def _make_slug(text: str, max_len: int = 30) -> str:
    """Create a short slug for dedup topic keys."""
    if not text:
        return "unknown"
    t = text.lower().strip()
    t = re.sub(r"[^\w\s]", "", t)
    t = re.sub(r"\s+", "_", t)
    t = t.strip("_")
    if len(t) > max_len:
        t = t[:max_len].rstrip("_")
    return t or "unknown"


@pyscript_compile  # noqa: F821
def _extract_speech_from_response(resp: dict) -> str:
    """Extract speech text from conversation.process response dict."""
    if not resp or not isinstance(resp, dict):
        return ""
    response = resp.get("response")
    if not isinstance(response, dict):
        return ""
    # An error reply carries its message as speech. It isn't text to relay (AP-94).
    if response.get("response_type") == "error":
        return ""
    speech = response.get("speech")
    if not isinstance(speech, dict):
        return ""
    plain = speech.get("plain")
    if not isinstance(plain, dict):
        return ""
    return plain.get("speech", "")


# ── L2 Memory Helpers ────────────────────────────────────────────────────────

async def _l2_set(
    key: str, value: str, tags: str,
    scope: str = "user", expiration_days: int = 3, owner: str = "",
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
        log.warning(f"email_promote: L2 set failed key={key}: {exc}")  # noqa: F821
        return False


# ── Counter + Helper Updates ─────────────────────────────────────────────────

def _get_email_count() -> int:
    """Read current priority email count from sensor."""
    try:
        return int(float(
            state.get("sensor.ai_email_priority_count") or 0  # noqa: F821
        ))
    except (TypeError, ValueError, NameError):
        return 0


def _set_email_count(count: int) -> None:
    """Set priority email count on sensor."""
    try:
        state.set(  # noqa: F821
            "sensor.ai_email_priority_count",
            max(0, min(999, count)),
            new_attributes={
                "icon": "mdi:email-alert",
                "friendly_name": "AI Email Priority Count",
            },
        )
    except Exception as exc:
        log.warning(f"email_promote: counter update failed: {exc}")  # noqa: F821


def _update_last_priority(subject: str) -> None:
    """Update last priority email subject helper."""
    try:
        state.set(  # noqa: F821
            "sensor.ai_email_last_priority",
            str(subject)[:255],
            new_attributes={
                "icon": "mdi:email-alert",
                "friendly_name": "AI Email Last Priority",
            },
        )
    except Exception as exc:
        log.warning(f"email_promote: last priority update failed: {exc}")  # noqa: F821


def _set_email_stale(stale_val: bool) -> None:
    """Set or clear the email stale flag (Gap 2)."""
    try:
        state.set(  # noqa: F821
            "sensor.ai_email_stale", "on" if stale_val else "off",
            new_attributes={
                "icon": "mdi:email-alert",
                "friendly_name": "AI Email Data Stale",
                # Read by packages/ai_system_recovery.yaml to find the
                # IMAP config entry to reload.
                "imap_sensor": _get_imap_sensor(),
            },
        )
    except Exception as exc:
        log.warning(f"email_promote: stale flag update failed: {exc}")  # noqa: F821


# ── LLM Budget Helpers ───────────────────────────────────────────────────────

def _get_budget_remaining() -> int:
    """Get LLM budget remaining percentage."""
    try:
        return int(float(
            state.get("sensor.ai_llm_budget_remaining") or "100"  # noqa: F821
        ))
    except (ValueError, TypeError, NameError):
        return 100


def _increment_llm_counter(cost: int = 1) -> None:
    """Increment LLM call counter after conversation.process."""
    try:
        current = int(float(
            state.get("sensor.ai_llm_calls_today") or 0  # noqa: F821
        ))
        state.set(  # noqa: F821
            "sensor.ai_llm_calls_today",
            min(current + cost, 999),
            new_attributes={
                "icon": "mdi:counter",
                "friendly_name": "AI LLM Calls Today",
            },
        )
    except Exception:
        pass


# ── Identity Check ───────────────────────────────────────────────────────────

def _resolve_person_from_imap(sensor_entity: str = "") -> str:
    """Resolve which person owns an IMAP sensor (Task 22).

    Checks get_person_config(slug, "imap_sensor") for each person.
    Falls back to first person if no match found.
    """
    if sensor_entity:
        for slug in get_person_slugs():
            if get_person_config(slug, "imap_sensor") == sensor_entity:
                return slug
    # Fallback: first person slug
    slugs = get_person_slugs()
    return slugs[0] if slugs else ""


# Last known-good identity confidence: {person: (score, monotonic_ts)}.
# A sensor reading `unknown`/`unavailable` means "no measurement right now",
# NOT "definitely not this person". The old code collapsed both to 0 via
# `or 0`, so a phone entering ColorOS doze (WiFi dropped for 1-3h) silently
# suppressed every email announcement behind reason="low_confidence (0%)".
_IDENTITY_CACHE: dict = {}
IDENTITY_STALE_S = 1800  # 30 min — past this we fail closed rather than guess


def _check_identity_confidence(person: str = "") -> int:
    """Get identity confidence score for a person.

    Returns the live score when the sensor has a numeric reading. When it does
    not, falls back to the last known-good score if it is fresher than
    IDENTITY_STALE_S; past that it returns 0 (fail closed — the privacy gate
    must not open just because presence data went missing).
    """
    if not person:
        person = resolve_active_user()
    if not person:
        return 0

    raw = None
    try:
        raw = state.get(f"sensor.identity_confidence_{person}")  # noqa: F821
    except (NameError, ValueError, TypeError):
        raw = None

    try:
        score = int(float(raw))
    except (TypeError, ValueError):
        score = None

    now_s = time.monotonic()
    if score is not None:
        _IDENTITY_CACHE[person] = (score, now_s)
        return score

    cached = _IDENTITY_CACHE.get(person)
    if cached and (now_s - cached[1]) <= IDENTITY_STALE_S:
        log.info(  # noqa: F821
            f"email_promote: identity sensor for {person} unreadable "
            f"({raw!r}) — using last known-good {cached[0]}% "
            f"({int(now_s - cached[1])}s old)"
        )
        return cached[0]

    return 0


# ── Priority Filter ──────────────────────────────────────────────────────────

def _filter_config() -> dict[str, str]:
    """Read the filter mode and lists from the helpers."""
    try:
        filter_mode = str(
            state.get("input_select.ai_email_filter_mode") or "whitelist"  # noqa: F821
        ).lower()
    except NameError:
        filter_mode = "whitelist"

    try:
        contacts_csv = str(
            state.get("input_text.ai_email_known_contacts") or ""  # noqa: F821
        )
    except NameError:
        contacts_csv = ""

    try:
        custom_kw_csv = str(
            state.get("input_text.ai_email_priority_keywords") or ""  # noqa: F821
        )
    except NameError:
        custom_kw_csv = ""

    try:
        blocked_csv = str(
            state.get("input_text.ai_email_blocked_senders") or ""  # noqa: F821
        )
    except NameError:
        blocked_csv = ""

    try:
        blocked_kw_csv = str(
            state.get("input_text.ai_email_blocked_keywords") or ""  # noqa: F821
        )
    except NameError:
        blocked_kw_csv = ""

    return {
        "mode": filter_mode, "contacts": contacts_csv, "keywords": custom_kw_csv,
        "blocked": blocked_csv, "blocked_keywords": blocked_kw_csv,
    }


def _is_priority(
    sender_email: str, sender_domain: str, subject: str, filters: dict[str, str],
) -> tuple:
    """Does this e-mail pass the filter? Returns (is_priority, reason).

    Used for arriving e-mails and for the unread count, so they always agree.
    """
    filter_mode = filters["mode"]
    contacts_csv = filters["contacts"]
    custom_kw_csv = filters["keywords"]
    blocked_csv = filters["blocked"]
    blocked_kw_csv = filters["blocked_keywords"]

    is_priority = False
    match_reason = "no_match"

    if filter_mode == "blacklist":
        # Blacklist: everything promoted EXCEPT blocked senders/keywords
        is_blocked = _check_contacts(
            sender_email, sender_domain, blocked_csv,
        )
        is_blocked_kw, blocked_kw_match = _check_blocked_keywords(
            subject, blocked_kw_csv,
        )
        if is_blocked:
            match_reason = f"blocked_sender ({sender_email})"
        elif is_blocked_kw:
            match_reason = f"blocked_keyword ({blocked_kw_match})"
        else:
            is_priority = True
            # Check contacts/keywords for reason labeling
            is_contact = _check_contacts(
                sender_email, sender_domain, contacts_csv,
            )
            is_keyword, matched_keyword = _check_keywords(
                subject, _get_priority_keywords(), custom_kw_csv,
            )
            if is_contact:
                match_reason = f"known_contact ({sender_email})"
            elif is_keyword:
                match_reason = f"keyword ({matched_keyword})"
            else:
                match_reason = "not_blocked (open filter)"
    elif filter_mode == "hybrid":
        # Hybrid: blocked senders/keywords filtered first, then only
        # contacts + keywords promoted. Unknown senders are filtered out.
        is_blocked = _check_contacts(
            sender_email, sender_domain, blocked_csv,
        )
        is_blocked_kw, blocked_kw_match = _check_blocked_keywords(
            subject, blocked_kw_csv,
        )
        if is_blocked:
            match_reason = f"blocked_sender ({sender_email})"
        elif is_blocked_kw:
            match_reason = f"blocked_keyword ({blocked_kw_match})"
        else:
            # Not blocked — check contacts + keywords (whitelist pass)
            is_contact = _check_contacts(
                sender_email, sender_domain, contacts_csv,
            )
            is_keyword, matched_keyword = _check_keywords(
                subject, _get_priority_keywords(), custom_kw_csv,
            )
            is_priority = is_contact or is_keyword
            if is_contact:
                match_reason = f"known_contact ({sender_email})"
            elif is_keyword:
                match_reason = f"keyword ({matched_keyword})"
            else:
                match_reason = "unknown_sender (hybrid filter)"
    else:
        # Whitelist: only contacts + keywords get through
        is_contact = _check_contacts(
            sender_email, sender_domain, contacts_csv,
        )
        is_keyword, matched_keyword = _check_keywords(
            subject, _get_priority_keywords(), custom_kw_csv,
        )
        is_priority = is_contact or is_keyword
        if is_contact:
            match_reason = f"known_contact ({sender_email})"
        elif is_keyword:
            match_reason = f"keyword ({matched_keyword})"

    return is_priority, match_reason


# ── Unread Count ─────────────────────────────────────────────────────────────
# sensor.ai_email_priority_count = the e-mails that are unread in the mailbox
# right now and pass the priority filter. Counting arrivals alone (what this
# module did until v1.1.21) never went down when an e-mail was read, and missed
# those that came in while the identity gate was closed.
#
# The IMAP sensor can't be used as the number: it doesn't know the filter, and
# it notices that an e-mail was read only when its connection is renewed.

UNREAD_WINDOW_DAYS = 7      # older unread e-mails don't count
UNREAD_MAX = 200            # newest first
UNREAD_TIMEOUT_S = 8        # whole mailbox visit
RECOUNT_DELAY_S = 10        # lets a burst of e-mails share one visit
RECOUNT_CACHE_S = 30        # Gmail limits the number of connections
RECOUNT_MAX_FAILS = 5       # in a row; then no more retries, and zero at midnight
COUNT_MIRROR_S = 43200      # the L2 copy expires after a day

_cleared_at: Any = None     # time of the last "I've read my emails"; None = not loaded
_mirrored: Any = None       # (count, monotonic) last written to L2
_recounting = False         # a mailbox visit is running
_recount_ok_at: Any = None  # monotonic end of the last good visit
_recount_fails = 0          # visits that failed in a row
_recount_scheduled = False
_count_triggers: list = []


@pyscript_executor  # noqa: F821
def _fetch_unread(cfg: dict, days: int, max_items: int, timeout_s: float) -> dict:
    """Return sender, subject and arrival time of the unread e-mails.

    READ-ONLY, same invariants as email_reader.py: select(readonly=True) and
    BODY.PEEK, because a \\Seen flag set here would silence every e-mail
    notification. An exception's text can hold the password (imaplib repeats
    the command), so only its type is reported.
    """
    import email as _email
    import imaplib as _imaplib
    import ssl as _ssl
    import time as _time
    from email.header import decode_header as _decode_header
    from email.header import make_header as _make_header
    from email.utils import parseaddr as _parseaddr

    # IMAP wants English month names whatever the locale.
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    deadline = _time.monotonic() + timeout_s
    imap = None
    step = "connect"

    def _left():
        left = deadline - _time.monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    try:
        ctx = _ssl.create_default_context()
        if not cfg.get("verify_ssl", True):
            ctx.check_hostname = False
            ctx.verify_mode = _ssl.CERT_NONE
        imap = _imaplib.IMAP4_SSL(
            cfg["server"], int(cfg.get("port") or 993),
            ssl_context=ctx, timeout=_left(),
        )
        step = "login"
        imap.sock.settimeout(_left())
        imap.login(cfg["username"], cfg["password"])

        step = "select"
        imap.sock.settimeout(_left())
        typ, _ = imap.select(cfg.get("folder") or "INBOX", readonly=True)
        if typ != "OK":
            return {"ok": False, "error": "select: rejected"}

        step = "search"
        imap.sock.settimeout(_left())
        # One day extra: SINCE compares dates only, the caller compares times.
        day = _time.gmtime(_time.time() - (days + 1) * 86400)
        since = "%02d-%s-%d" % (day.tm_mday, months[day.tm_mon - 1], day.tm_year)
        typ, data = imap.uid(
            "SEARCH", None, "UNSEEN", "UNDELETED", "SINCE", since)
        if typ != "OK":
            return {"ok": False, "error": "search: rejected"}
        uids = data[0].split() if data and data[0] else []
        if not uids:
            return {"ok": True, "messages": []}

        step = "fetch"
        imap.sock.settimeout(_left())
        typ, raw = imap.uid(
            "FETCH", b",".join(uids[-max_items:]).decode(),
            "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])",
        )
        if typ != "OK":
            return {"ok": False, "error": "fetch: rejected"}

        messages = []
        for i, part in enumerate(raw):
            if not isinstance(part, tuple) or len(part) < 2:
                continue
            # A server may send INTERNALDATE before or after the header block.
            meta = part[0]
            if i + 1 < len(raw) and isinstance(raw[i + 1], bytes):
                meta += b" " + raw[i + 1]
            arrived = _imaplib.Internaldate2tuple(meta)
            msg = _email.message_from_bytes(part[1])
            # Some newsletters put bare UTF-8 in the subject; msg["Subject"]
            # would lose its accents, and with them a blocked keyword.
            subject = ""
            for name, value in msg.raw_items():
                if name.lower() == "subject":
                    subject = str(value).encode(
                        "utf-8", "surrogateescape").decode("utf-8", "replace")
                    break
            try:
                subject = str(_make_header(_decode_header(subject)))
            except Exception:
                pass
            messages.append({
                "sender": str(_parseaddr(str(msg["From"] or ""))[1]),
                "subject": " ".join(subject.split()),
                "arrived": _time.mktime(arrived) if arrived else None,
            })
        return {"ok": True, "messages": messages}
    except Exception as exc:
        return {"ok": False, "error": "%s: %s" % (step, type(exc).__name__)}
    finally:
        if imap is not None:
            try:
                imap.sock.settimeout(1)
                imap.logout()
            except Exception:
                pass


async def _mailbox_config() -> dict:
    """Connection data of the IMAP entry behind imap_sensor; {} = no mailbox."""
    imap_sensor = _get_imap_sensor()
    if not imap_sensor:
        return {}
    entry_id = await _resolve_config_entry_id_sync(ENTITY_REGISTRY_FILE, imap_sensor)
    if not entry_id:
        return {}
    try:
        entry = hass.config_entries.async_get_entry(entry_id)  # noqa: F821
        if entry is None or entry.domain != "imap":
            return {}
        return dict(entry.data)
    except Exception:
        return {}


async def _load_cleared_at() -> float:
    """Time of the last "I've read my emails", from L2 (survives a restart)."""
    global _cleared_at
    if _cleared_at is not None:
        return _cleared_at
    person = _resolve_person_from_imap(_get_imap_sensor())
    try:
        result = pyscript.memory_get(  # noqa: F821
            key=f"email_priority_cleared:{person}", owner=person)
        resp = await result
    except Exception:
        return 0.0  # memory isn't ready yet; ask again next time
    if not resp or (
        resp.get("status") == "error"
        and resp.get("error") not in ("not_found", "ambiguous")
    ):
        return 0.0  # couldn't look (database locked)
    try:
        _cleared_at = float(resp.get("value") or 0)
    except (TypeError, ValueError):
        _cleared_at = 0.0
    return _cleared_at


async def _mirror_count(count: int, person: str) -> None:
    """Copy the count to L2 (for agent access via memory_get)."""
    global _mirrored
    now_s = time.monotonic()
    if _mirrored and _mirrored[0] == count and now_s - _mirrored[1] < COUNT_MIRROR_S:
        return
    if await _l2_set(
        key=f"email_priority_count:{person}", value=str(count),
        tags=f"email {person} count", scope="user", expiration_days=1,
        owner=person,
    ):
        _mirrored = (count, now_s)


async def _recount(force: bool = False) -> dict[str, Any]:
    """Count the unread priority e-mails in the mailbox and publish the number.

    status: ok | cached | unavailable (the last number stays) | no_mailbox,
    disabled, test_mode (nothing counted; arrivals are counted as they come).
    """
    global _recounting, _recount_ok_at, _recount_fails

    if (
        _helper_str("input_boolean.ai_email_promotion_enabled", "on") == "off"
        or _helper_str("input_boolean.ai_email_master_toggle", "on") == "off"
    ):
        return {"status": "disabled", "count": _get_email_count()}
    if _check_test_mode():
        return {"status": "test_mode", "count": _get_email_count()}

    # One visit at a time: wait for the running one, but not for a stuck one.
    waited = 0.0
    while _recounting and waited < UNREAD_TIMEOUT_S + 1:
        await task.sleep(0.25)  # noqa: F821
        waited += 0.25
    if (
        not force and _recount_ok_at is not None
        and time.monotonic() - _recount_ok_at < RECOUNT_CACHE_S
    ):
        return {"status": "cached", "count": _get_email_count()}

    _recounting = True
    try:
        cfg = await _mailbox_config()
        if not cfg:
            return {"status": "no_mailbox", "count": _get_email_count()}
        await _load_cleared_at()
        found = await _fetch_unread(
            cfg, UNREAD_WINDOW_DAYS, UNREAD_MAX, UNREAD_TIMEOUT_S)
    except Exception as exc:
        found = {"ok": False, "error": type(exc).__name__}
    finally:
        _recounting = False

    if not found.get("ok"):
        _recount_fails += 1
        log.warning(  # noqa: F821
            f"email_promote: mailbox not counted ({found.get('error')}), "
            f"keeping {_get_email_count()}"
        )
        return {"status": "unavailable", "count": _get_email_count()}

    # Read after the visit: a clear during it must win.
    floor = max(_cleared_at or 0.0, time.time() - UNREAD_WINDOW_DAYS * 86400)
    filters = _filter_config()
    unread = 0
    count = 0
    for msg in found["messages"]:
        if msg["arrived"] is not None and msg["arrived"] <= floor:
            continue
        unread += 1
        _, sender_email = _extract_sender_parts(msg["sender"])
        is_priority, _ = _is_priority(
            sender_email, _extract_domain(sender_email), msg["subject"], filters)
        if is_priority:
            count += 1

    before = _get_email_count()
    _set_email_count(count)
    _recount_fails = 0
    _recount_ok_at = time.monotonic()
    await _mirror_count(count, _resolve_person_from_imap(_get_imap_sensor()))
    log.info(  # noqa: F821
        f"email_promote: {count} unread priority e-mail(s) "
        f"({unread} unread, was {before})"
    )
    return {"status": "ok", "count": count, "unread": unread}


async def _recount_soon() -> None:
    """Recount in RECOUNT_DELAY_S; calls in the meantime share that visit."""
    global _recount_scheduled
    if _recount_scheduled:
        return
    _recount_scheduled = True
    try:
        await task.sleep(RECOUNT_DELAY_S)  # noqa: F821
    finally:
        _recount_scheduled = False
    await _recount(force=True)


def _count_trigger_factory(entity_id: str):
    """Create the @state_trigger for the IMAP sensor (its name is config)."""
    @state_trigger(entity_id, state_check_now=False)  # noqa: F821
    async def _trig(value=None, **kwargs):
        if value not in (None, "unknown", "unavailable"):
            await _recount_soon()
    return _trig


# ── Core Processing Logic ───────────────────────────────────────────────────

async def _process_email(
    sender: str, subject: str, test_mode: bool, suppress_tts: str = "false",
    person: str = "",
) -> dict[str, Any]:
    """Core email processing logic.

    1. Check identity confidence (privacy gate)
    2. Extract sender parts
    3. Check against known contacts
    4. Check against priority keywords
    5. If priority: write to L2, increment counter
    6. If urgent: also announce via TTS dedup (routed through persona LLM)
    """
    if not person:
        person = resolve_active_user()

    # ── Identity gate ──
    confidence = _check_identity_confidence(person)
    id_min = _helper_int("input_number.ai_identity_confidence_min", 70)
    if confidence < id_min:
        reason = f"low_confidence ({confidence}%)"
        if test_mode:
            log.info(  # noqa: F821
                f"email_promote [TEST]: SUPPRESSED {reason} "
                f"sender={sender} subject={subject}"
            )
        return {
            "status": "ok", "promoted": False,
            "reason": reason, "filter_result": "suppressed",
        }

    # ── Extract sender parts ──
    sender_name, sender_email = _extract_sender_parts(sender)
    sender_domain = _extract_domain(sender_email)

    # ── Priority check (mode-dependent) ──
    is_priority, match_reason = _is_priority(
        sender_email, sender_domain, subject, _filter_config())

    # ── Urgent check (applies in both modes) ──
    is_urgent, urgent_keyword = _check_urgent(subject, _get_urgent_keywords())

    # ── Not priority → filtered out ──
    if not is_priority:
        if test_mode:
            log.info(  # noqa: F821
                f"email_promote [TEST]: FILTERED "
                f"sender={sender_email} subject={subject} "
                f"reason={match_reason}"
            )
        return {
            "status": "ok", "promoted": False,
            "reason": match_reason, "filter_result": "filtered",
            "sender": sender_email, "subject": subject,
        }

    # ── Priority match — promote to L2 ──
    timestamp = int(time.time())
    l2_key = f"email_priority:{person}:{timestamp}"
    l2_value = f"{sender_name}: {subject}"
    l2_tags = f"email {person} priority"
    filter_result = "urgent" if is_urgent else "priority"

    if test_mode:
        log.info(  # noqa: F821
            f"email_promote [TEST]: {filter_result.upper()} "
            f"sender={sender_email} subject={subject} "
            f"reason={match_reason}"
            + (f" urgent_keyword={urgent_keyword}" if is_urgent else "")
        )
        return {
            "status": "ok", "promoted": False,
            "reason": match_reason, "filter_result": filter_result,
            "sender": sender_email, "subject": subject,
            "test_skip": True,
        }

    # Write individual email to L2
    l2_ok = await _l2_set(
        key=l2_key, value=l2_value, tags=l2_tags,
        scope="user", expiration_days=3, owner=person,
    )

    # Add this arrival; _recount_soon() replaces the number by what is really
    # unread, unless there is no mailbox to ask.
    new_count = _get_email_count() + 1
    _set_email_count(new_count)
    await _mirror_count(new_count, person)

    # Update last priority subject
    _update_last_priority(subject)
    _set_email_stale(False)  # Gap 2: clear stale on successful email processing

    # ── Urgent → TTS announcement via dedup ──
    tts_announced = False
    llm_used = False
    _suppress = str(suppress_tts).lower() in ("true", "1", "yes", "on")
    if is_urgent and not _suppress:
        sender_slug = _make_slug(sender_email.split("@")[0])
        subject_slug = _make_slug(subject[:30])

        # Get TTS voice + agent entity from dispatcher (pipeline-aware)
        announce_voice = _helper_str("input_text.ai_default_tts_voice", "tts.home_assistant_cloud")
        agent_entity = ""
        announce_voice_id = ""
        persona = ""  # read by the dedup_announce metadata below; was never set (NameError)
        dispatch_resp = None
        try:
            dispatch_call = pyscript.agent_dispatch(  # noqa: F821
                wake_word="email_alert",
                intent_text="urgent email notification",
                skip_continuity=True,
            )
            dispatch_resp = await dispatch_call
            if dispatch_resp and dispatch_resp.get("tts_engine"):
                announce_voice = dispatch_resp["tts_engine"]
            if dispatch_resp:
                agent_entity = dispatch_resp.get("agent", "")
                announce_voice_id = dispatch_resp.get("tts_voice", "")
                persona = dispatch_resp.get("persona", "") or ""
        except Exception:
            pass  # Fallback voice is fine

        # Build raw announcement text
        raw_text = (
            f"Priority email from {sender_name}. "
            f"Subject: {subject}."
        )
        speech_text = raw_text

        # LLM persona reformulation (budget-gated)
        budget = _get_budget_remaining()
        budget_threshold = _helper_int("input_number.ai_budget_personality_threshold", 20)
        if agent_entity and budget >= budget_threshold:
            try:
                prompt = EMAIL_ANNOUNCE_PROMPT.format(text=raw_text)
                conv_resp = await hass.services.async_call(  # noqa: F821
                    "conversation", "process",
                    # [MARKER] prefix (style guide 8, Pattern 7b): assist_tts_reroute
                    # answers any conversation.process text that does not start
                    # with '[' a second time, as if it were a UC3 voice command.
                    {"agent_id": agent_entity, "text": "[EMAIL ALERT] " + prompt},
                    blocking=True,
                    return_response=True,
                )
                llm_speech = _extract_speech_from_response(conv_resp)
                if llm_speech:
                    speech_text = llm_speech
                    llm_used = True
                    log.info(  # noqa: F821
                        f"email_promote: LLM reformulation ok "
                        f"({len(llm_speech)} chars)"
                    )
            except Exception as exc:
                log.warning(  # noqa: F821
                    f"email_promote: LLM reformulation failed "
                    f"({exc}), using raw text"
                )
            _increment_llm_counter(1)
        elif not agent_entity:
            log.info(  # noqa: F821
                "email_promote: no agent_entity from dispatch, "
                "skipping LLM reformulation"
            )
        else:
            log.info(  # noqa: F821
                f"email_promote: budget at {budget}%, "
                "skipping LLM reformulation"
            )

        try:
            tts_call = pyscript.dedup_announce(  # noqa: F821
                topic=f"email_{sender_slug}_{subject_slug}",
                source="email_follow_me",
                text=speech_text,
                voice=announce_voice,
                voice_id=announce_voice_id,
                priority=1 if is_urgent else 2,
                target_mode="presence",
                metadata={
                    "agent_name": persona or "rick",
                    "message": (speech_text or subject or "")[:200],
                    "topic": "email",
                    "source": "email_promote",
                },
            )
            tts_resp = await tts_call
            tts_announced = (
                tts_resp is not None
                and tts_resp.get("status") == "ok"
                and tts_resp.get("announced", False)
            )
        except Exception as exc:
            log.warning(  # noqa: F821
                f"email_promote: dedup_announce failed: {exc}"
            )

    return {
        "status": "ok",
        "promoted": l2_ok,
        "filter_result": filter_result,
        "reason": match_reason,
        "sender": sender_email,
        "subject": subject,
        "l2_key": l2_key,
        "count": new_count,
        "tts_announced": tts_announced,
        "llm_used": llm_used,
    }


# ── Services ─────────────────────────────────────────────────────────────────

@service(supports_response="only")  # noqa: F821
async def email_promote_process(
    sender: str = "",
    subject: str = "",
    suppress_tts: str = "false",
):
    """
    yaml
    name: Email Promote Process
    description: >-
      Process an incoming email through the priority filter. Checks sender
      against known contacts and subject against priority keywords. Priority
      emails are written to L2 memory. Urgent emails also get TTS announcement
      via dedup_announce with persona LLM reformulation. Called by the
      imap_content automation.
    fields:
      sender:
        name: Sender
        description: >-
          Email sender field (e.g., "John Doe <john@example.com>").
        required: true
        example: "Amazon <ship-confirm@amazon.com>"
        selector:
          text:
      subject:
        name: Subject
        description: Email subject line.
        required: true
        example: "Your package has shipped!"
        selector:
          text:
      suppress_tts:
        name: Suppress TTS
        description: >-
          When "true", urgent emails are still promoted to L2 but the
          TTS announcement is skipped. Used when email_follow_me
          instances already handle announcements.
        required: false
        example: "true"
        selector:
          text:
    """
    t_start = time.monotonic()
    # A long subject arrives folded over several lines.
    subject = " ".join(str(subject or "").split())

    # Kill switch
    try:
        enabled = str(
            state.get("input_boolean.ai_email_promotion_enabled") or "on"  # noqa: F821
        ).lower()
    except NameError:
        enabled = "on"

    if enabled == "off":
        result = {
            "status": "ok", "op": "email_promote",
            "promoted": False, "reason": "disabled",
            "elapsed_ms": 0,
        }
        _set_result("ok", **result)
        return result

    test_mode = _check_test_mode()

    # Resolve person from IMAP sensor (Task 22)
    imap_sensor = _get_imap_sensor()
    person = _resolve_person_from_imap(imap_sensor)
    process_result = await _process_email(sender, subject, test_mode, suppress_tts, person=person)
    # Also when the identity gate or the filter stopped it: others may have
    # been read since.
    task.create(_recount_soon)  # noqa: F821

    elapsed = round((time.monotonic() - t_start) * 1000, 1)
    process_result["op"] = "email_promote"
    process_result["elapsed_ms"] = elapsed
    process_result["test_mode"] = test_mode

    sensor_state = "test" if test_mode else process_result.get("status", "ok")
    _set_result(sensor_state, **process_result)

    log.info(  # noqa: F821
        f"email_promote: {process_result.get('filter_result', 'unknown')} "
        f"sender={process_result.get('sender', '?')} "
        f"reason={process_result.get('reason', '?')} "
        f"{elapsed}ms{' [TEST]' if test_mode else ''}"
    )

    return process_result


@service(supports_response="optional")  # noqa: F821
async def email_refresh_count(force: bool = False):
    """
    yaml
    name: Email Refresh Count
    description: >-
      Count the unread priority emails in the mailbox now and update
      sensor.ai_email_priority_count. Opens the mailbox read-only: nothing is
      marked as read. If the mailbox can't be reached, the last number stays.
      Without an imap_sensor in entity_config.yaml it does nothing, and the
      count follows arriving emails.
    fields:
      force:
        name: Force
        description: Count again even when the last count is under 30 seconds old.
        required: false
        default: false
        selector:
          boolean:
    """
    t_start = time.monotonic()
    result = await _recount(force=str(force).lower() in ("true", "1", "yes", "on"))
    result["op"] = "email_refresh_count"
    result["elapsed_ms"] = round((time.monotonic() - t_start) * 1000, 1)
    return result


@service(supports_response="optional")  # noqa: F821
async def email_clear_count(current_count: int = -1):
    """
    yaml
    name: Email Clear Count
    description: >-
      Reset the priority email counter to zero. Call when user says "I've read
      my emails". Unread emails that are already there no longer count, also
      after a restart; only later ones do. Also clears the count in L2 memory.

      Requires current_count parameter — the count the agent observed from
      system context. If agent omits it (-1) or it mismatches the sensor,
      a warning is logged but the clear still proceeds (the sensor value
      may have changed since the agent read it). The mismatch log is useful
      for detecting LLM tool-pretense (AP-82).
    fields:
      current_count:
        name: Current count
        description: The count the agent observed from context
        required: false
        default: -1
        selector:
          number:
            min: -1
            max: 9999
            mode: box
    """
    global _cleared_at, _mirrored
    t_start = time.monotonic()

    # Read actual sensor value before clearing
    try:
        actual = int(float(state.get("sensor.ai_email_priority_count") or 0))  # noqa: F821
    except Exception:
        actual = -1

    # Validate agent's claim (if provided)
    count_verified = False
    count_mismatch = False
    if current_count is not None and int(current_count) >= 0:
        if int(current_count) == actual:
            count_verified = True
        else:
            count_mismatch = True
            log.warning(  # noqa: F821
                f"email_promote: agent passed current_count={current_count} but "
                f"sensor shows {actual} — possible LLM tool-pretense or stale read "
                f"(clear proceeding anyway)"
            )
    else:
        log.warning(  # noqa: F821
            "email_promote: email_clear_count called without current_count — "
            "LLM may have fabricated the call (AP-82 tool pretense)"
        )

    _cleared_at = time.time()
    _set_email_count(0)
    _mirrored = None

    # Clear L2 rolling count for all persons (Task 22)
    for person in get_person_slugs():
        await _l2_set(
            key=f"email_priority_count:{person}", value="0",
            tags=f"email {person} count", scope="user", expiration_days=1,
            owner=person,
        )

    # Remember when, so that a recount after a restart leaves them out too.
    person = _resolve_person_from_imap(_get_imap_sensor())
    await _l2_set(
        key=f"email_priority_cleared:{person}", value=str(int(_cleared_at)),
        tags=f"email {person} cleared", scope="user",
        expiration_days=UNREAD_WINDOW_DAYS + 1, owner=person,
    )

    elapsed = round((time.monotonic() - t_start) * 1000, 1)

    result = {
        "status": "ok", "op": "email_clear_count",
        "count_before": actual, "count": 0,
        "agent_claimed_count": int(current_count) if current_count is not None else -1,
        "count_verified": count_verified,
        "count_mismatch": count_mismatch,
        "elapsed_ms": elapsed,
    }

    _set_result("ok", **result)
    log.info(  # noqa: F821
        f"email_promote: counter cleared ({actual}→0, "
        f"verified={count_verified}) {elapsed}ms"
    )

    return result


# ── T24-3b: IMAP Health Check ─────────────────────────────────────────────────

def _get_imap_sensor() -> str:
    """IMAP sensor from entity_config.yaml imap_sensor; "" = IMAP upkeep is off.

    Empty turns off the health check, the stale check and the startup
    catch-up reload; email classification still runs.
    """
    value = load_entity_config().get("imap_sensor")
    return value.strip() if isinstance(value, str) else ""


@pyscript_executor  # noqa: F821
def _resolve_config_entry_id_sync(registry_file: str, entity_id: str) -> str:
    """Return the config_entry_id that owns entity_id, or "" if none (AP-55).

    homeassistant.reload_config_entry must be given an entry_id: reloading by
    target was deprecated in HA 2026.10 and stops working in 2027.4 (AP-85).
    """
    import json as _json
    from pathlib import Path as _Path

    registry_path = _Path(registry_file)
    if not registry_path.exists():
        return ""
    try:
        data = _json.loads(registry_path.read_text())
    except Exception:
        return ""
    for ent in data.get("data", {}).get("entities", []):
        if ent.get("entity_id") == entity_id:
            return ent.get("config_entry_id") or ""
    return ""


async def _check_imap_health() -> None:
    """Check IMAP sensor availability and notify on failure."""
    try:
        imap_sensor = _get_imap_sensor()
        if not imap_sensor:
            return  # entity_config.yaml names no IMAP sensor
        imap_state = state.get(imap_sensor)  # noqa: F821
        if imap_state in (None, "unavailable", "unknown"):
            log.warning(  # noqa: F821
                f"email_promote: IMAP sensor {imap_sensor} is "
                f"{imap_state or 'missing'} — email processing may fail"
            )
            _set_email_stale(True)
            await service.call(  # noqa: F821
                "persistent_notification", "create",
                title="Email Integration: IMAP Unavailable",
                message=(
                    f"IMAP sensor ({imap_sensor}) is {imap_state or 'missing'}. "
                    f"Check IMAP credentials and integration in "
                    f"Settings → Integrations."
                ),
                notification_id="ai_imap_failure",
            )
        else:
            # IMAP healthy — dismiss any lingering alert
            _set_email_stale(False)
            await service.call(  # noqa: F821
                "persistent_notification", "dismiss",
                notification_id="ai_imap_failure",
            )
    except Exception:
        pass


# ── Startup ──────────────────────────────────────────────────────────────────

@time_trigger("startup")  # noqa: F821
async def email_promote_startup():
    """Initialize email promotion status sensor."""
    global _count_triggers
    _ensure_result_entity_name(force=True)
    _set_result("idle", op="startup")
    if _get_imap_sensor():
        _count_triggers = [_count_trigger_factory(_get_imap_sensor())]
    # Delay to let IMAP sensor load
    await task.sleep(30)  # noqa: F821
    await _check_imap_health()

    # Gap 4: Reload IMAP config entry to re-fire events for unread messages.
    # Fixes startup race condition where IMAP events fire before automations are ready.
    # blocking=False prevents hanging on IMAP reconnect/IDLE setup.
    try:
        imap_sensor = _get_imap_sensor()
        entry_id = ""
        if imap_sensor:
            entry_id = await _resolve_config_entry_id_sync(ENTITY_REGISTRY_FILE, imap_sensor)
        if not imap_sensor:
            log.info(  # noqa: F821
                "email_promote: no imap_sensor in entity_config.yaml — skipping IMAP reload"
            )
        elif not entry_id:
            log.warning(  # noqa: F821
                f"email_promote: no config entry found for {imap_sensor} — skipping IMAP reload"
            )
        else:
            log.info(f"email_promote: requesting IMAP reload for {imap_sensor} (entry {entry_id})")  # noqa: F821
            await service.call(  # noqa: F821
                "homeassistant", "reload_config_entry",
                entry_id=entry_id,
                blocking=False,
            )
            log.info("email_promote: IMAP config entry reload dispatched — catch-up events will fire")  # noqa: F821
    except Exception as exc:
        log.warning(f"email_promote: IMAP reload failed (non-fatal): {exc}")  # noqa: F821

    log.info("email_promote.py loaded — email priority filter idle")  # noqa: F821
    # The seeded count is 0 after a restart, while e-mails may still be unread.
    await _recount_soon()


# ── Midnight Reset ───────────────────────────────────────────────────────────

@time_trigger("cron(2 0 * * *)")  # noqa: F821
async def email_promote_midnight():
    """Recount after midnight; without a mailbox, start the day at zero."""
    global _mirrored
    result = await _recount(force=True)
    # A short outage keeps the last number. Without this limit, a mailbox that
    # never answers would let the tally of arrivals grow for days.
    keep = result["status"] == "ok" or (
        result["status"] == "unavailable" and _recount_fails < RECOUNT_MAX_FAILS)
    if not keep:
        _set_email_count(0)
        _mirrored = None

        # Midnight reset for all persons (Task 22)
        for person in get_person_slugs():
            await _l2_set(
                key=f"email_priority_count:{person}", value="0",
                tags=f"email {person} count", scope="user", expiration_days=1,
                owner=person,
            )
        log.info("email_promote: midnight reset — counter cleared")  # noqa: F821

    await _check_imap_health()


# ── Periodic Stale Check (Gap 2) ─────────────────────────────────────────────

@time_trigger("cron(*/30 * * * *)")  # noqa: F821
async def email_check_stale():
    """Flag email as stale if IMAP sensor hasn't changed in N minutes."""
    try:
        imap_sensor = _get_imap_sensor()
        if not imap_sensor:
            return  # entity_config.yaml names no IMAP sensor
        imap_state = state.get(imap_sensor)  # noqa: F821
        if imap_state in (None, "unavailable", "unknown"):
            _set_email_stale(True)
            return
        if 0 < _recount_fails < RECOUNT_MAX_FAILS:
            await _recount(force=True)

        try:
            raw_timeout = state.get("input_number.ai_email_stale_timeout")  # noqa: F821
            timeout_min = int(float(raw_timeout)) if raw_timeout not in (None, "unknown", "unavailable") else 120
        except (TypeError, ValueError):
            timeout_min = 120

        last_changed = state.get(imap_sensor + ".last_changed")  # noqa: F821
        if last_changed:
            from datetime import datetime, timezone
            changed_dt = datetime.fromisoformat(str(last_changed))
            age_min = (datetime.now(timezone.utc) - changed_dt).total_seconds() / 60
            if age_min > timeout_min:
                _set_email_stale(True)
            else:
                _set_email_stale(False)
        else:
            _set_email_stale(False)
    except Exception as exc:
        log.warning(f"email_promote: stale check failed: {exc}")  # noqa: F821
