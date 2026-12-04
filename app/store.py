"""Where the office lives between restarts.

Free plan only: one row in Supabase holds the team and the task log, so a
redeploy or a cold start does not wipe who works here. Nothing here runs when
SUPABASE_URL and SUPABASE_SECRET_KEY are not set, and every call is best-effort:
if the database is slow or down the app keeps working in memory.
"""
import json
import os
import urllib.error
import urllib.request

URL = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
KEY = (os.getenv("SUPABASE_SECRET_KEY") or "").strip()
TABLE = "ceo_state"
ROW = 1
LAST_ERROR = ""   # last failure, so the app can say what went wrong without leaking the key


def enabled():
    """True when the database settings are present."""
    return bool(URL and KEY)


def _call(method, path, body=None, extra=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{URL}/rest/v1/{path}", data=data, method=method)
    req.add_header("apikey", KEY)
    req.add_header("Authorization", f"Bearer {KEY}")
    req.add_header("Content-Type", "application/json")
    for k, v in (extra or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            raw = r.read().decode() or "null"
    except urllib.error.HTTPError as e:  # keep the database's own words in the message
        raise RuntimeError(f"{e.code} {e.reason}: {e.read().decode()[:200]}") from None
    return json.loads(raw)


def load():
    """The saved office, or None when nothing is saved or the database is off."""
    if not enabled():
        return None
    try:
        rows = _call("GET", f"{TABLE}?id=eq.{ROW}&select=data")
        if isinstance(rows, list) and rows:
            data = rows[0].get("data")
            return data if isinstance(data, dict) else None
    except Exception as e:  # noqa: BLE001
        globals()["LAST_ERROR"] = f"load: {type(e).__name__}: {e}"[:300]
        return None
    return None


def save(data):
    """Write the office. True when it landed."""
    if not enabled():
        return False
    try:
        _call("POST", TABLE, {"id": ROW, "data": data},
              {"Prefer": "resolution=merge-duplicates,return=minimal"})
        globals()["LAST_ERROR"] = ""
        return True
    except Exception as e:  # noqa: BLE001
        globals()["LAST_ERROR"] = f"save: {type(e).__name__}: {e}"[:300]
        return False
