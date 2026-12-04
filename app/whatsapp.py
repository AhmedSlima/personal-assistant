"""WhatsApp Cloud API webhook (Meta official). Owner-only by phone allowlist."""
import hashlib
import hmac
import logging
import os
from collections import deque

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response

from .agent import run_task
from .router import AllProvidersFailed, Router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("assistant")

app = FastAPI()
router = Router()
GRAPH = "https://graph.facebook.com/v21.0"  # verify the current Graph API version in Meta docs
WABA = os.environ.get("WA_BUSINESS_ACCOUNT_ID", "")
RECENT = deque(maxlen=50)  # last requests, so a delivery problem shows up without a log dashboard


def allowed(number):
    return number in [n.strip() for n in os.environ.get("OWNER_NUMBERS", "").split(",") if n.strip()]


def send(to, text):
    url = f"{GRAPH}/{os.environ['WA_PHONE_NUMBER_ID']}/messages"
    body = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text[:4000]}}
    try:
        r = httpx.post(url, headers={"Authorization": "Bearer " + os.environ["WA_ACCESS_TOKEN"]},
                       json=body, timeout=30)
    except Exception as e:  # network failure: log it instead of losing the reply silently
        log.error("send to ...%s raised %s: %s", to[-4:], type(e).__name__, e)
        return None
    if r.status_code == 200:
        log.info("send to ...%s ok", to[-4:])
    else:
        log.error("send to ...%s failed: %s %s", to[-4:], r.status_code, r.text[:300])
    return r


def handle(sender, text):
    if text.strip() in ("/models", "models"):
        rows = [f"{r['provider']} ({r['tier']}): {'on' if r['enabled'] else 'off'}" for r in router.status()] 
        return send(sender, "\n".join(rows))
    try:
        r = run_task(sender, "default", text, router=router)
        send(sender, f"{r['summary']}\n\nmodels: {', '.join(r['models'])}")
    except AllProvidersFailed as e:
        send(sender, "All free models are rate limited right now, try again in a few minutes.\n" + str(e)[:300])
    except Exception as e:
        log.error("handle failed for ...%s: %s: %s", sender[-4:], type(e).__name__, e)
        send(sender, f"Error: {type(e).__name__}")


@app.middleware("http")
async def log_requests(request: Request, call_next):
    response = await call_next(request)
    sig = "signed" if request.headers.get("x-hub-signature-256") else "unsigned"
    RECENT.append({"method": request.method, "path": request.url.path,
                   "status": response.status_code, "sig": sig})
    log.info("%s %s %s %s", request.method, request.url.path, response.status_code, sig)
    return response


@app.get("/")
@app.get("/health")
def health():
    return {"ok": True}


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
        log.warning("webhook signature rejected")
        raise HTTPException(403)
    for entry in (await request.json()).get("entry", []):
        for ch in entry.get("changes", []):
            for m in ch.get("value", {}).get("messages", []):
                log.info("webhook message type=%s from ...%s allowed=%s",
                         m.get("type"), str(m.get("from", ""))[-4:], allowed(m.get("from", "")))
                if m.get("type") == "text" and allowed(m["from"]):  # everyone else is ignored
                    bg.add_task(handle, m["from"], m["text"]["body"])
    return {"ok": True}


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
    log.info("admin subscribe waba=%s subscribe=%s list=%s", waba, sub.status_code, check.status_code)
    return out
