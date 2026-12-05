"""Spotify Connect desktop-token health check and keep-alive.

WHY THIS EXISTS
  SpotifyPlus can only wake an *inactive* Spotify Connect device (Sonos,
  Chromecast) when a Spotify Desktop Player OAuth token is present at
  /config/.storage/spotifyplus_tokens.json. Without it the service raises
  "Spotify Desktop Client Application access token was not authorized".

  The library refreshes that token only when it USES it, so a token nobody has
  used for a while looks old without being broken. Judging it by age raised
  false alarms (71 days of "stale" after a house move, with a valid token).
  This module instead proves the token still works: when the access token has
  expired it refreshes it exactly the way the library does and saves the
  result, which also keeps it in use. It alarms only when Spotify rejects the
  refresh token (a Spotify password change, or access revoked at
  spotify.com/account/apps).

  A dead token must be minted again with the Spotify Desktop client id (PKCE
  flow, scope "streaming") in a browser on another machine, then copied back to
  .storage/. The flow cannot run on the HA box.

LIBRARY CONTRACT (spotifywebapipython 1.0.300, checked 2026-12-05)
  - Token key: "SpotifyWebApiAuthCodePkce/<clientId>/<loginId>".
  - The library asks for scope ["streaming"] and DELETES the stored token when
    the stored scope differs (AuthClient.HasScopeChanged). So the refresh sends
    the stored scope, and the stored scope is always kept, never the response's.
  - Spotify rotates the refresh token on every refresh: the new one must be
    written back, or the token dies.
  - The library writes the file as json indent=4, sort_keys=True; so do we.
  - On a rejected refresh the library deletes the token. This module does not:
    it leaves the file for a human and raises a notification.

Sensor:
  sensor.ai_spotify_connect_token_status
    ok | dead | check_failed | missing | unreadable
    attrs: expires_at, profile_id, refreshed, last_error, checked
  missing = no desktop token is set up (normal for a household that never
  minted one; logged at info level only).

Pyscript notes:
  - AP-55: open() is blocked in regular pyscript context -> @pyscript_executor
  - AP-71: pyscript builtins (state.set/log/service.call) cannot be called from
    executor context, so the executor returns plain data and the async caller
    writes the sensor, logs and notifies.
  - AP-57: no generator expressions.
"""

RESULT_ENTITY = "sensor.ai_spotify_connect_token_status"
TOKEN_PATH = "/config/.storage/spotifyplus_tokens.json"
TOKEN_URL = "https://accounts.spotify.com/api/token"
PKCE_PROVIDER = "SpotifyWebApiAuthCodePkce"
REFRESH_MARGIN_S = 300
HTTP_TIMEOUT_S = 20
NOTIFY_ID = "spotify_connect_token_dead"


@pyscript_executor  # noqa: F821
def _check_and_refresh(path, now_ts):
    """Check the desktop token and refresh it when the access token expired.

    Runs as native Python (file + network I/O). Read, refresh, re-read and
    write all happen in this one call. Returns a plain dict:
      status      ok | dead | check_failed | missing | unreadable
      expires_at  access-token expiry (epoch seconds) after the check
      profile     Spotify login id from the token key
      refreshed   True when this call refreshed and saved the token
      error       short reason when not plainly ok
      scope_mismatch  scopes Spotify returned, when they differ from the
                  stored ones (the stored scope is kept regardless)
    """
    import json as _json
    import os as _os
    import urllib.error as _uerr
    import urllib.parse as _uparse
    import urllib.request as _ureq

    result = {
        "status": "unreadable",
        "expires_at": 0.0,
        "profile": "",
        "refreshed": False,
        "error": "",
        "scope_mismatch": "",
    }

    def _load():
        with open(path, "r") as fh:
            return _json.load(fh)

    try:
        data = _load()
    except FileNotFoundError:
        result["status"] = "missing"
        return result
    except (ValueError, OSError) as exc:
        result["error"] = "cannot read token file: " + type(exc).__name__
        return result

    if not isinstance(data, dict):
        result["error"] = "token file is not a JSON object"
        return result

    # Pick the desktop (PKCE) entry; with several login ids, the newest one.
    key = ""
    newest = -1.0
    for k in sorted(data.keys()):
        entry = data.get(k)
        if not k.startswith(PKCE_PROVIDER + "/") or not isinstance(entry, dict):
            continue
        try:
            exp = float(entry.get("expires_at") or 0)
        except (TypeError, ValueError):
            exp = 0.0
        if exp >= newest:
            newest = exp
            key = k

    if not key:
        result["status"] = "missing"
        return result

    parts = key.split("/")
    client_id = parts[1] if len(parts) >= 3 else ""
    result["profile"] = parts[-1]
    entry = data[key]
    result["expires_at"] = newest
    refresh_token = entry.get("refresh_token") or ""
    if not client_id or not refresh_token:
        result["error"] = "token entry has no client id or refresh token"
        return result

    # Still valid: SpotifyPlus used it recently, nothing to prove.
    if newest > now_ts + REFRESH_MARGIN_S:
        result["status"] = "ok"
        return result

    scope = entry.get("scope") or []
    if isinstance(scope, str):
        scope = scope.split()

    body = _uparse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "scope": " ".join(scope),
    }).encode("utf-8")
    req = _ureq.Request(
        TOKEN_URL,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )

    try:
        with _ureq.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            payload = _json.loads(resp.read().decode("utf-8"))
    except _uerr.HTTPError as exc:
        err_code = ""
        try:
            err_code = str(_json.loads(exc.read().decode("utf-8")).get("error") or "")
        except Exception:  # noqa: BLE001 - body is best-effort detail only
            err_code = ""
        if exc.code in (400, 401) and err_code in ("invalid_grant", "invalid_client"):
            result["status"] = "dead"
        else:
            result["status"] = "check_failed"
        result["error"] = ("HTTP " + str(exc.code) + " " + err_code).strip()
        return result
    except Exception as exc:  # noqa: BLE001 - URLError, timeout, bad JSON
        result["status"] = "check_failed"
        result["error"] = (type(exc).__name__ + ": " + str(exc))[:160]
        return result

    access = payload.get("access_token") if isinstance(payload, dict) else None
    if not access:
        result["status"] = "check_failed"
        result["error"] = "Spotify response has no access_token"
        return result

    # Re-read just before writing: if SpotifyPlus refreshed (or removed) the
    # token while we were talking to Spotify, its write wins.
    try:
        current = _load()
    except Exception as exc:  # noqa: BLE001
        result["status"] = "check_failed"
        result["error"] = "refreshed but cannot re-read token file: " + type(exc).__name__
        return result
    cur_entry = current.get(key) if isinstance(current, dict) else None
    if not isinstance(cur_entry, dict):
        result["status"] = "missing"
        result["error"] = "token removed during the check; not written"
        return result
    if cur_entry.get("refresh_token") != refresh_token:
        result["status"] = "ok"
        result["error"] = "token changed during the check; not written"
        try:
            result["expires_at"] = float(cur_entry.get("expires_at") or 0)
        except (TypeError, ValueError):
            pass
        return result

    try:
        expires_in = int(payload.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600

    new_entry = dict(cur_entry)
    new_entry["access_token"] = access
    new_entry["expires_in"] = expires_in
    new_entry["expires_at"] = now_ts + expires_in
    new_entry["token_type"] = payload.get("token_type") or cur_entry.get("token_type") or "Bearer"
    if payload.get("refresh_token"):
        new_entry["refresh_token"] = payload["refresh_token"]
    # scope: always keep the stored one (see LIBRARY CONTRACT).

    resp_scope = payload.get("scope")
    if isinstance(resp_scope, str):
        resp_scope = resp_scope.split()
    if isinstance(resp_scope, list) and sorted(resp_scope) != sorted(scope):
        result["scope_mismatch"] = " ".join(sorted(resp_scope))

    current[key] = new_entry
    tmp = path + ".new"
    try:
        with open(tmp, "w") as fh:
            _json.dump(current, fh, indent=4, sort_keys=True)
            fh.flush()
            _os.fsync(fh.fileno())
        _os.replace(tmp, path)
    except OSError as exc:
        # The refresh token was rotated but not saved, so the stored one may
        # now be rejected. Say so loudly.
        result["status"] = "check_failed"
        result["error"] = "refreshed but could not save the new token: " + type(exc).__name__
        return result

    result["status"] = "ok"
    result["refreshed"] = True
    result["expires_at"] = new_entry["expires_at"]
    return result


async def _publish(res):
    import datetime

    icons = {
        "ok": "mdi:spotify",
        "dead": "mdi:key-alert",
        "check_failed": "mdi:cloud-alert",
        "missing": "mdi:key-remove",
        "unreadable": "mdi:file-alert",
    }
    status = res["status"]
    state.set(  # noqa: F821
        RESULT_ENTITY,
        status,
        new_attributes={
            "icon": icons.get(status, "mdi:key"),
            "friendly_name": "AI Spotify Connect Token Status",
            "expires_at": round(float(res["expires_at"] or 0), 0),
            "profile_id": res["profile"],
            "refreshed": bool(res["refreshed"]),
            "last_error": res["error"],
            "checked": datetime.datetime.now().isoformat(timespec="seconds"),
        },
    )


def _notify_dead(error):
    """Raise a persistent notification when Spotify rejects the token."""
    try:
        service.call(  # noqa: F821
            "persistent_notification", "create",
            title="Spotify Connect token rejected",
            message=(
                "Spotify rejected the Spotify Desktop Player token in "
                "`.storage/spotifyplus_tokens.json` (" + error + "). Music "
                "follow-me can no longer wake an inactive Sonos or Connect "
                "speaker. Mint the token again in a browser (Spotify Desktop "
                "client id, PKCE, scope `streaming`) and copy it back."
            ),
            notification_id=NOTIFY_ID,
        )
    except Exception:  # noqa: BLE001
        pass


def _dismiss_dead():
    """Clear the notification once the token works again."""
    try:
        service.call(  # noqa: F821
            "persistent_notification", "dismiss",
            notification_id=NOTIFY_ID,
        )
    except Exception:  # noqa: BLE001
        pass


async def _run_check():
    import time

    res = await _check_and_refresh(TOKEN_PATH, time.time())
    await _publish(res)
    status = res["status"]
    profile = res["profile"] or "?"

    if res["scope_mismatch"]:
        log.warning(  # noqa: F821
            f"spotify_connect_token: Spotify returned scopes "
            f"'{res['scope_mismatch']}'; kept the stored scope so SpotifyPlus "
            f"does not discard the token"
        )

    if status == "ok":
        _dismiss_dead()
        if res["refreshed"]:
            log.info(f"spotify_connect_token: ok, refreshed (profile={profile})")  # noqa: F821
        else:
            log.info(  # noqa: F821
                f"spotify_connect_token: ok (profile={profile})"
                + (f" — {res['error']}" if res["error"] else "")
            )
    elif status == "dead":
        log.error(  # noqa: F821
            f"spotify_connect_token: Spotify rejected the desktop token "
            f"({res['error']}, profile={profile}); Connect transfers to "
            f"inactive speakers will fail until it is minted again"
        )
        _notify_dead(res["error"])
    elif status == "missing":
        log.info(  # noqa: F821
            "spotify_connect_token: no Spotify Desktop token set up"
            + (f" ({res['error']})" if res["error"] else "")
        )
    else:
        log.warning(  # noqa: F821
            f"spotify_connect_token: {status} ({res['error']}); "
            f"will retry at the next check"
        )
    return status


@time_trigger("cron(17 6 * * *)")  # noqa: F821
def spotify_connect_token_daily():
    """Daily check — offset off the hour to avoid the startup herd."""
    task.create(_run_check)  # noqa: F821  (pass the func, never call it)


@time_trigger("startup")  # noqa: F821
def spotify_connect_token_startup():
    """Seed the sensor at boot so it is never 'unknown'."""
    task.create(_run_check)  # noqa: F821  (pass the func, never call it)


@service  # noqa: F821
def spotify_connect_token_check():
    """yaml
    name: Spotify Connect Token Check
    description: >-
      Check the Spotify Desktop Player token used to wake inactive Spotify
      Connect speakers. When its access token has expired, refresh it the way
      SpotifyPlus does and save it. Updates
      sensor.ai_spotify_connect_token_status.
    """
    task.create(_run_check)  # noqa: F821  (pass the func, never call it)
