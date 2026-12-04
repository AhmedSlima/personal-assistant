"""Jarvis: a mastermind that plans, hands subtasks to sub-agents, and reports back.

Free models only: every call goes through the same Router as the WhatsApp assistant, so it
uses whichever free provider has a key and skips paid tiers unless ALLOW_PAID=1.
"""
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .router import AllProvidersFailed, Router

MAX_AGENTS = 3
MAX_PER_HOUR = 20          # per session, keeps a public page from burning the free tiers
LIMIT = {}                 # session_id -> [timestamps]
LOCK = threading.Lock()

PLANNER = (
    "You are the mastermind of a small team of AI sub-agents. The user talks to you by voice, "
    "so keep your own words short. Split the request into at most {n} independent subtasks and give "
    "each one to a sub-agent with a short role name (for example Researcher, Builder, Critic). "
    "Reply with JSON only, no prose and no code fences: "
    '{{"say": "one short sentence to the user", "tasks": [{{"agent": "Researcher", "task": "what to do"}}]}} '
    "If the request needs no delegation, return an empty tasks list. "
    "Write the tasks in the same language the user used."
)

AGENT = (
    "You are {agent}, a focused sub-agent on a small team. Do only the task you are given, "
    "concretely and briefly. Answer in the same language the user used. "
    "Never claim you ran code, opened a browser or used tools: you can only reason and write."
)

SYNTH = (
    "You are the mastermind speaking to the user out loud. Using your sub-agents' results below, "
    "answer the original request in the user's language, in at most 120 words, plain spoken prose. "
    "If a sub-agent failed, say what is missing instead of inventing it."
)


def _extract_json(text):
    """Pull the first JSON object out of a model reply."""
    if not text:
        raise ValueError("empty reply")
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    body = fenced.group(1) if fenced else text
    start = body.find("{")
    if start < 0:
        raise ValueError("no JSON object")
    depth = 0
    for i in range(start, len(body)):
        if body[i] == "{":
            depth += 1
        elif body[i] == "}":
            depth -= 1
            if depth == 0:
                return json.loads(body[start:i + 1])
    raise ValueError("unbalanced JSON")


def make_plan(question, model):
    """Ask the mastermind for a plan. Falls back to a single sub-agent if the reply is unusable."""
    try:
        res = model.chat([{"role": "system", "content": PLANNER.format(n=MAX_AGENTS)},
                          {"role": "user", "content": question}], role="chat")
        data = _extract_json(res["message"].get("content") or "")
        tasks = []
        for t in (data.get("tasks") or [])[:MAX_AGENTS]:
            agent = str(t.get("agent") or "Helper")[:24]
            task = str(t.get("task") or "").strip()
            if task:
                tasks.append({"agent": agent, "task": task})
        return {"say": str(data.get("say") or "")[:300], "tasks": tasks,
                "model": f"{res['provider']}/{res['model']}"}
    except (AllProvidersFailed, ValueError, KeyError, TypeError):
        return {"say": "", "tasks": [{"agent": "Helper", "task": question}], "model": ""}


def run_agent(name, task, question, model):
    try:
        res = model.chat([{"role": "system", "content": AGENT.format(agent=name)},
                          {"role": "user", "content": f"User asked: {question}\n\nYour task: {task}"}],
                         role="chat")
        return {"agent": name, "task": task, "status": "done",
                "output": (res["message"].get("content") or "")[:1500],
                "model": f"{res['provider']}/{res['model']}"}
    except AllProvidersFailed as e:
        return {"agent": name, "task": task, "status": "failed", "output": str(e)[:300], "model": ""}
    except Exception as e:  # never let one sub-agent sink the answer
        return {"agent": name, "task": task, "status": "failed",
                "output": f"{type(e).__name__}: {e}"[:300], "model": ""}


def synthesise(question, results, model):
    joined = "\n\n".join(
        f"### {r['agent']} ({r['status']})\ntask: {r['task']}\nresult: {r['output']}" for r in results
    ) or "no sub-agent results"
    try:
        res = model.chat([{"role": "system", "content": SYNTH},
                          {"role": "user", "content": f"User asked: {question}\n\nSub-agent results:\n{joined}"}],
                         role="chat")
        return (res["message"].get("content") or "").strip(), f"{res['provider']}/{res['model']}"
    except AllProvidersFailed as e:
        return ("كل الموديلات المجانية مشغولة دلوقتي، جرّب بعد شوية.\n" if _is_arabic(question)
                else "All free models are busy right now, try again in a moment.") + f"\n({str(e)[:200]})", ""


def _is_arabic(text):
    return any("\u0600" <= ch <= "\u06ff" for ch in text or "")


def _rate_ok(session):
    now = time.time()
    with LOCK:
        hits = [t for t in LIMIT.get(session, []) if now - t < 3600]
        if len(hits) >= MAX_PER_HOUR:
            LIMIT[session] = hits
            return False
        hits.append(now)
        LIMIT[session] = hits
        return True


class ChatIn(BaseModel):
    message: str
    session_id: str = "anon"


class JarvisRouter(Router):
    """Same providers as the assistant, but low-latency ones first: this is a voice loop."""

    ORDER = ("groq", "gemini", "openrouter", "nvidia", "zai")

    def candidates(self, role):
        out = super().candidates(role)
        rank = {name: i for i, name in enumerate(self.ORDER)}
        return sorted(out, key=lambda pm: rank.get(pm[0]["name"], len(rank)))


def build_router():
    return JarvisRouter()


api = APIRouter()
model = build_router()


def _sse(event, payload):
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@api.post("/jarvis/chat")
def jarvis_chat(body: ChatIn):
    """One-shot version: plan, run the sub-agents, answer. Used by tests and simple clients."""
    question = (body.message or "").strip()
    if not question:
        raise HTTPException(400, "empty message")
    if not _rate_ok(body.session_id):
        raise HTTPException(429, "rate limit: 20 requests per hour per session")
    plan = make_plan(question, model)
    with ThreadPoolExecutor(max_workers=MAX_AGENTS) as pool:
        results = [f.result() for f in [pool.submit(run_agent, t["agent"], t["task"], question, model)
                                        for t in plan["tasks"]]] if plan["tasks"] else []
    answer, used = synthesise(question, results, model)
    return {"reply": answer, "say": plan["say"], "agents": results,
            "models": sorted({plan["model"], used} - {""})}


@api.post("/jarvis/stream")
def jarvis_stream(body: ChatIn):
    """Same work, streamed as server-sent events so the page can show each agent working."""
    question = (body.message or "").strip()
    if not question:
        raise HTTPException(400, "empty message")
    if not _rate_ok(body.session_id):
        raise HTTPException(429, "rate limit: 20 requests per hour per session")

    def gen():
        plan = make_plan(question, model)
        yield _sse("plan", {"say": plan["say"], "tasks": plan["tasks"], "model": plan["model"]})
        results = []
        if plan["tasks"]:
            with ThreadPoolExecutor(max_workers=MAX_AGENTS) as pool:
                futures = {}
                for t in plan["tasks"]:
                    futures[pool.submit(run_agent, t["agent"], t["task"], question, model)] = t
                    yield _sse("agent_start", t)
                for f in as_completed(futures):
                    r = f.result()
                    results.append(r)
                    yield _sse("agent_done", r)
        answer, used = synthesise(question, results, model)
        yield _sse("final", {"reply": answer, "models": sorted({plan["model"], used} - {""})})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
