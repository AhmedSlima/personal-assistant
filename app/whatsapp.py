"""WhatsApp Cloud API webhook (Meta official). Owner-only by phone allowlist."""
import hashlib
import hmac
import os

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response

from .agent import run_task
from .router import AllProvidersFailed, Router

app = FastAPI()
router = Router()
GRAPH = "https://graph.facebook.com/v21.0"  # verify the current Graph API version in Meta docs


def allowed(number):
    return number in [n.strip() for n in os.environ.get("OWNER_NUMBERS", "").split(",") if n.strip()]


def send(to, text):
    httpx.post(f"{GRAPH}/{os.environ['WA_PHONE_NUMBER_ID']}/messages",
               headers={"Authorization": "Bearer " + os.environ["WA_ACCESS_TOKEN"]},
               json={"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text[:4000]}}, timeout=30)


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
        send(sender, f"Error: {type(e).__name__}")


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
        raise HTTPException(403)
    for entry in (await request.json()).get("entry", []):
        for ch in entry.get("changes", []):
            for m in ch.get("value", {}).get("messages", []):
                if m.get("type") == "text" and allowed(m["from"]):  # everyone else is ignored
                    bg.add_task(handle, m["from"], m["text"]["body"])
    return {"ok": True}
