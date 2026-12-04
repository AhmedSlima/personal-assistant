"""WhatsApp Cloud API webhook (Meta official). Owner-only by phone allowlist."""
import hashlib
import hmac
import json
import logging
import os
from collections import deque

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from . import store
from .agent import run_task
from .jarvis import api as jarvis_api
from .router import AllProvidersFailed, Router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("assistant")

app = FastAPI()

# The Jarvis page is served by GitHub Pages, so the browser calls this service cross-origin.
app.add_middleware(CORSMiddleware,
                   allow_origins=["https://ahmedslima.github.io",
                                  "http://localhost:8000", "http://127.0.0.1:8000"],
                   allow_methods=["GET", "POST", "OPTIONS"],
                   allow_headers=["*"])
app.include_router(jarvis_api)

router = Router()
GRAPH = "https://graph.facebook.com/v21.0"  # verify the current Graph API version in Meta docs
WABA = os.environ.get("WA_BUSINESS_ACCOUNT_ID", "")
RECENT = deque(maxlen=50)  # last requests, so a delivery problem shows up without a log dashboard


def note(msg):
    """Uvicorn resets logging config on startup, so print straight to stdout."""
    print(msg, flush=True)


def owners():
    return [n.strip() for n in os.environ.get("OWNER_NUMBERS", "").split(",") if n.strip()]


def owner_ids():
    """WhatsApp sends a business-scoped user id (from_user_id) instead of a phone number,
    so the owner is matched by that id as well. Replies always go to an owner phone number."""
    return [i.strip() for i in os.environ.get("OWNER_IDS", "").split(",") if i.strip()]


def allowed(ident):
    return bool(ident) and (ident in owners() or ident in owner_ids())


def reply_to(sender):
    if sender in owners():
        return sender
    return owners()[0] if owners() else sender


def send(to, text):
    url = f"{GRAPH}/{os.environ['WA_PHONE_NUMBER_ID']}/messages"
    body = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text[:4000]}}
    try:
        r = httpx.post(url, headers={"Authorization": "Bearer " + os.environ["WA_ACCESS_TOKEN"]},
                       json=body, timeout=30)
    except Exception as e:  # network failure: log it instead of losing the reply silently
        note(f"send to ...{to[-4:]} raised {type(e).__name__}: {e}")
        return None
    if r.status_code == 200:
        note(f"send to ...{to[-4:]} ok")
    else:
        note(f"send to ...{to[-4:]} failed: {r.status_code} {r.text[:400]}")
    return r


def handle(sender, text, who=""):
    note(f"handle reply to ...{sender[-4:]} for ...{str(who)[-6:]}")
    if text.strip() in ("/models", "models"):
        rows = [f"{r['provider']} ({r['tier']}): {'on' if r['enabled'] else 'off'}" for r in router.status()]
        return send(sender, "\n".join(rows))
    try:
        r = run_task(sender, "default", text, router=router)
        send(sender, f"{r['summary']}\n\nmodels: {', '.join(r['models'])}")
    except AllProvidersFailed as e:
        note(f"handle ...{sender[-4:]} all providers failed: {e}")
        send(sender, "All free models are rate limited right now, try again in a few minutes.\n" + str(e)[:300])
    except Exception as e:
        note(f"handle ...{sender[-4:]} failed: {type(e).__name__}: {e}")
        send(sender, f"Error: {type(e).__name__}")


@app.middleware("http")
async def log_requests(request: Request, call_next):
    response = await call_next(request)
    sig = "signed" if request.headers.get("x-hub-signature-256") else "unsigned"
    RECENT.append({"method": request.method, "path": request.url.path,
                   "status": response.status_code, "sig": sig})
    note(f"{request.method} {request.url.path} {response.status_code} {sig}")
    return response


@app.get("/")
@app.get("/health")
def health():
    return {"ok": True, "db": store.enabled()}


@app.get("/webhook")
def verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == os.environ.get("WA_VERIFY_TOKEN"):
        return Response(q.get("hub.challenge"), media_type="text/plain")
    raise HTTPException(403)


@app.post("/webhook")
async def incoming(request: Request, bg: BackgroundTasks):
    raw = await request.body()
    secret = os.environ.get("WA_APP_SECRET", "")
    sig = request.headers.get("x-hub-signature-256", "")
    good = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not secret or not hmac.compare_digest(sig, good):
        note("webhook: signature rejected")
        raise HTTPException(403)
    try:
        payload = json.loads(raw or b"{}")
    except Exception:
        note("webhook: body was not JSON")
        return {"ok": True}
    for entry in payload.get("entry") or []:
        for ch in entry.get("changes") or []:
            value = ch.get("value") or {}
            msgs = value.get("messages") or []
            contacts = value.get("contacts") or []
            wa_id = str((contacts[0] or {}).get("wa_id") or "") if contacts else ""
            if not msgs:
                note(f"webhook: field={ch.get('field')} no messages, value keys={list(value)[:8]}")
                continue
            note("webhook: value " + _shape(value))
            for m in msgs:
                sender = m.get("from") or wa_id or m.get("from_user_id")
                mtype = m.get("type")
                note(f"webhook: message type={mtype} from={str(sender or '')[-4:]} keys={list(m)[:10]}")
                if not sender:
                    note("webhook: message without a sender, skipped")
                    continue
                if mtype == "text" and (m.get("text") or {}).get("body"):
                    if allowed(sender):
                        bg.add_task(handle, reply_to(sender), m["text"]["body"], sender)
                    else:
                        note(f"webhook: sender ...{sender[-6:]} is not an owner")
                elif allowed(sender):
                    bg.add_task(send, reply_to(sender), "I can only handle text messages for now.")
    return {"ok": True}


def _shape(value):
    """Payload shape for the log, with message bodies redacted."""
    try:
        v = json.loads(json.dumps(value))
    except Exception:
        return str(value)[:300]
    for msg in v.get("messages") or []:
        if isinstance(msg, dict) and isinstance(msg.get("text"), dict):
            msg["text"]["body"] = "<redacted>"
    return json.dumps(v)[:1200]


def _admin_ok(key):
    expected = os.environ.get("WA_VERIFY_TOKEN", "")
    return bool(expected) and key == expected


@app.get("/admin/recent")
def admin_recent(key: str = ""):
    """Last requests seen by this process, newest last. For diagnosing webhook delivery."""
    if not _admin_ok(key):
        raise HTTPException(403)
    return {"recent": list(RECENT)}


@app.get("/admin/subscribe")
def admin_subscribe(key: str = ""):
    """Check the token, then make sure this app is subscribed to the WhatsApp Business Account.

    Meta only delivers message webhooks to apps subscribed at the WABA level; a verified
    callback URL alone is not enough. Values are never returned.
    """
    if not _admin_ok(key):
        raise HTTPException(403)
    waba = WABA or "1628253745291785"
    headers = {"Authorization": "Bearer " + os.environ.get("WA_ACCESS_TOKEN", "")}
    out = {}
    phone = httpx.get(f"{GRAPH}/{os.environ.get('WA_PHONE_NUMBER_ID', '')}", headers=headers,
                      params={"fields": "display_phone_number,verified_name"}, timeout=30)
    out["phone"] = {"status": phone.status_code, "body": phone.text[:400]}
    sub = httpx.post(f"{GRAPH}/{waba}/subscribed_apps", headers=headers, timeout=30)
    out["subscribe"] = {"status": sub.status_code, "body": sub.text[:400]}
    check = httpx.get(f"{GRAPH}/{waba}/subscribed_apps", headers=headers, timeout=30)
    out["subscribed_apps"] = {"status": check.status_code, "body": check.text[:800]}
    note(f"admin subscribe waba={waba} subscribe={sub.status_code} list={check.status_code}")
    return out
