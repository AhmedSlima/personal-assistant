"""كود إلا ربع (Code Illa Rob3): an office of AI staff. A CEO plans, staff members do the work, tools help.

Free models only: every call goes through the same Router as the WhatsApp assistant, so it
uses whichever free provider has a key and skips paid tiers unless ALLOW_PAID=1.
"""
import ast
import json
import operator
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from . import sandbox
from .router import AllProvidersFailed, Router

MAX_AGENTS = 3
MAX_PER_HOUR = 20          # per session, keeps a public page from burning the free tiers
MEMORY_TURNS = 3           # short-term memory: how many earlier exchanges each answer sees
MEMORY = {}                # session_id -> [{"you": ..., "jarvis": ...}, ...]
LIMIT = {}                 # session_id -> [timestamps]
LOCK = threading.Lock()

# The staff. Names are fixed so the office looks the same every time he opens it.
STAFF = {
    "architect": {"name": "Youssef", "role": "Software Architect", "room": "Architecture Room", "emoji": "\U0001F4D0"},
    "security": {"name": "Bassem", "role": "Security Engineer", "room": "Security Lab", "emoji": "\U0001F6E1\uFE0F"},
    "backend": {"name": "Karim", "role": "Backend", "room": "Backend Bay", "emoji": "\U0001F6E0\uFE0F"},
    "frontend": {"name": "Ziad", "role": "Frontend", "room": "Frontend Studio", "emoji": "\U0001F3A8"},
    "review": {"name": "Tarek", "role": "QA & Review", "room": "Review Desk", "emoji": "\U0001F9D0"},
    "devops": {"name": "Hisham", "role": "DevOps", "room": "Deploy Room", "emoji": "\U0001F680"},
}
MASTER = {"name": "Omar", "role": "CEO", "room": "CEO Office", "emoji": "\U0001F9E0"}

PLANNER = (
    "You are {master}, the CEO of كود إلا ربع (Code Illa Rob3), a small software company staffed by AI "
    "engineers. The user "
    "talks to you by voice, so keep your own words short. Split the request into at most {n} subtasks "
    "and assign each to one staff member: architecture (designs the structure, data model and build "
    "plan), security (threat model, auth, secrets, input validation, vulnerability review), backend "
    "(Python, APIs, data, algorithms), frontend (HTML, CSS, JavaScript, UI), review (tests the work, "
    "finds bugs and gaps), or devops (deployment, hosting, config, CI). "
    "A subtask may use one tool: lookup, which fetches a URL and returns its text (put the URL in tool_input), "
    "or calc, which evaluates arithmetic (put the expression in tool_input). Leave tool empty when not needed. "
    "Reply with JSON only, no prose and no code fences: "
    '{{"say": "one short sentence to the user", "tasks": [{{"agent": "research", "task": "what to do", '
    '"tool": "lookup", "tool_input": "https://example.com"}}]}} '
    "If the request needs no delegation, return an empty tasks list. Write tasks in the user's language."
)

AGENT = (
    "You are {name}, the {role} at كود إلا ربع (Code Illa Rob3), a small software company. Do only the task you are given, "
    "concretely and briefly, and answer in the same language the user used. "
    "Never claim you ran code, opened a browser or used tools beyond the tool result given to you."
)

SYNTH = (
    "You are {master}, the CEO of كود إلا ربع (Code Illa Rob3), speaking to the user out loud. Using your "
    "staff's results below, "
    "answer the original request in the user's language, in at most 120 words, plain spoken prose. "
    "Name only the staff who actually worked on it, using the names and roles given below; never invent "
    "other roles or people. If a staff member failed, say what is missing instead of inventing it."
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


# --- tools -------------------------------------------------------------------
OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
       ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
       ast.USub: operator.neg, ast.FloorDiv: operator.floordiv}


def calc(expr):
    """Arithmetic only. No names, no calls, no attribute access: this is not code execution."""
    def ev(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in OPS:
            return OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in OPS:
            return OPS[type(node.op)](ev(node.operand))
        raise ValueError("only numbers and + - * / // % ** are allowed")
    if len(expr) > 200:
        raise ValueError("expression too long")
    return ev(ast.parse(expr, mode="eval").body)


def lookup(url):
    """Fetch a page and return its readable text. http(s) only, small pages only."""
    if not re.match(r"^https?://", url or ""):
        raise ValueError("give a full http(s) URL")
    r = httpx.get(url, timeout=20, follow_redirects=True,
                  headers={"User-Agent": "jarvis-office/1.0 (+https://ahmedslima.github.io/personal-assistant/)"})
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", r.text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return f"HTTP {r.status_code}. {text[:1500]}"


def use_tool(name, arg):
    if name == "calc":
        return str(calc(arg))
    if name == "lookup":
        return lookup(arg)
    return ""


# --- office ------------------------------------------------------------------
def _memory(session):
    with LOCK:
        return list(MEMORY.get(session, []))[-MEMORY_TURNS:]


def _remember(session, question, answer):
    with LOCK:
        rows = MEMORY.setdefault(session, [])
        rows.append({"you": question[:400], "jarvis": answer[:600]})
        del rows[:-10]


def _context(session):
    rows = _memory(session)
    if not rows:
        return ""
    return "Earlier in this conversation:\n" + "\n".join(
        f"user: {r['you']}\nassistant: {r['jarvis']}" for r in rows) + "\n\n"


def make_plan(question, model, session):
    try:
        res = model.chat([{"role": "system", "content": PLANNER.format(master=MASTER["name"], n=MAX_AGENTS)},
                          {"role": "user", "content": _context(session) + question}], role="chat")
        data = _extract_json(res["message"].get("content") or "")
        tasks = []
        for t in (data.get("tasks") or [])[:MAX_AGENTS]:
            agent = str(t.get("agent") or "architect").lower().strip()
            key = agent if agent in STAFF else "architect"
            task = str(t.get("task") or "").strip()
            if task:
                tasks.append({"agent": key, "name": STAFF[key]["name"], "role": STAFF[key]["role"],
                              "room": STAFF[key]["room"], "emoji": STAFF[key]["emoji"],
                              "task": task, "tool": str(t.get("tool") or "").lower().strip(),
                              "tool_input": str(t.get("tool_input") or "").strip()})
        return {"say": str(data.get("say") or "")[:300], "tasks": tasks,
                "model": f"{res['provider']}/{res['model']}"}
    except (AllProvidersFailed, ValueError, KeyError, TypeError):
        return {"say": "", "model": "",
                "tasks": [{"agent": "architect", "name": STAFF["architect"]["name"],
                           "role": STAFF["architect"]["role"], "room": STAFF["architect"]["room"],
                           "emoji": STAFF["architect"]["emoji"], "task": question,
                           "tool": "", "tool_input": ""}]}


def run_agent(t, question, model, session):
    out = {"agent": t["agent"], "name": t["name"], "role": t["role"], "room": t["room"],
           "emoji": t["emoji"], "task": t["task"], "tool": t.get("tool") or "", "status": "done",
           "output": "", "model": ""}
    tool_note = ""
    if t.get("tool"):
        try:
            tool_note = f"\n\nTool {t['tool']} returned: {use_tool(t['tool'], t['tool_input'])}"
        except Exception as e:
            tool_note = f"\n\nTool {t['tool']} failed: {type(e).__name__}: {e}"
    try:
        res = model.chat([{"role": "system", "content": AGENT.format(name=t["name"], role=t["role"])},
                          {"role": "user",
                           "content": f"{_context(session)}User asked: {question}\n\nYour task: {t['task']}{tool_note}"}],
                         role="chat")
        out["output"] = (res["message"].get("content") or "")[:1500]
        out["model"] = f"{res['provider']}/{res['model']}"
    except AllProvidersFailed as e:
        out["status"], out["output"] = "failed", str(e)[:300]
    except Exception as e:  # never let one staff member sink the answer
        out["status"], out["output"] = "failed", f"{type(e).__name__}: {e}"[:300]
    return out


def synthesise(question, results, model, session):
    joined = "\n\n".join(
        f"### {r['name']} ({r['role']}, {r['status']})\ntask: {r['task']}\nresult: {r['output']}"
        for r in results) or "no staff results"
    try:
        res = model.chat([{"role": "system", "content": SYNTH.format(master=MASTER["name"])},
                          {"role": "user", "content": f"{_context(session)}User asked: {question}\n\n"
                                                      f"Staff results:\n{joined}"}], role="chat")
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


api = APIRouter()
model = JarvisRouter()


def _sse(event, payload):
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@api.get("/jarvis/office")
def office():
    """Who works here. The page draws the rooms from this."""
    return {"master": MASTER, "staff": list(STAFF.values())}


@api.post("/jarvis/chat")
def jarvis_chat(body: ChatIn):
    """One-shot: plan, staff work in parallel, mastermind answers."""
    question = (body.message or "").strip()
    if not question:
        raise HTTPException(400, "empty message")
    if not _rate_ok(body.session_id):
        raise HTTPException(429, "rate limit: 20 requests per hour per session")
    plan = make_plan(question, model, body.session_id)
    results = []
    if plan["tasks"]:
        with ThreadPoolExecutor(max_workers=MAX_AGENTS) as pool:
            futures = [pool.submit(run_agent, t, question, model, body.session_id) for t in plan["tasks"]]
            results = [f.result() for f in futures]
    answer, used = synthesise(question, results, model, body.session_id)
    _remember(body.session_id, question, answer)
    return {"reply": answer, "say": plan["say"], "staff": results,
            "models": sorted({plan["model"], used} - {""})}


@api.post("/jarvis/stream")
def jarvis_stream(body: ChatIn):
    """Same work, streamed so the office fills in while it happens."""
    question = (body.message or "").strip()
    if not question:
        raise HTTPException(400, "empty message")
    if not _rate_ok(body.session_id):
        raise HTTPException(429, "rate limit: 20 requests per hour per session")

    def gen():
        plan = make_plan(question, model, body.session_id)
        yield _sse("plan", {"say": plan["say"], "tasks": plan["tasks"], "model": plan["model"],
                            "memory": len(_memory(body.session_id))})
        results = []
        if plan["tasks"]:
            with ThreadPoolExecutor(max_workers=MAX_AGENTS) as pool:
                futures = {}
                for t in plan["tasks"]:
                    futures[pool.submit(run_agent, t, question, model, body.session_id)] = t
                    yield _sse("staff_start", t)
                for f in as_completed(futures):
                    r = f.result()
                    results.append(r)
                    yield _sse("staff_done", r)
        answer, used = synthesise(question, results, model, body.session_id)
        _remember(body.session_id, question, answer)
        yield _sse("final", {"reply": answer, "models": sorted({plan["model"], used} - {""})})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --- the office as a workspace: hire staff, assign tasks, read the log ----------
from pydantic import BaseModel as _BM  # noqa: E402

TASKS = []      # newest last: {id, agent, name, task, status, output, at}
STAFF_ORDER = ["master", "research", "engineering", "review"]

# The office is kept in Supabase (free plan) so a restart does not wipe the team.
from . import store  # noqa: E402


def _persist():
    """Write the team and the task log. Silent when the database is not set up."""
    return store.save({
        "staff": {k: {"name": v.get("name"), "role": v.get("role"), "room": v.get("room"),
                      "emoji": v.get("emoji"), "done": v.get("done", 0)} for k, v in STAFF.items()},
        "tasks": TASKS[-20:],
    })


_saved = store.load()
if _saved:
    for _k, _v in (_saved.get("staff") or {}).items():
        if isinstance(_v, dict) and _v.get("name"):
            STAFF[_k] = {"name": str(_v["name"])[:20], "role": str(_v.get("role") or "Research")[:20],
                         "room": str(_v.get("room") or "")[:24],
                         "emoji": str(_v.get("emoji") or "\U0001F9D1"),
                         "done": int(_v.get("done") or 0)}
    if isinstance(_saved.get("tasks"), list):
        TASKS.extend(_saved["tasks"][-20:])


class HireIn(_BM):
    name: str
    role: str = "Research"
    room: str = ""
    emoji: str = "\U0001F9D1"


class TaskIn(_BM):
    agent: str
    task: str


ROLE_NAMES = ["Software Architect", "Security Engineer", "Backend", "Frontend", "QA & Review", "DevOps"]
CANDIDATES = []   # three suggested hires, generated once per server run


class MeetingIn(_BM):
    topic: str
    a: str
    b: str


@api.post("/kortex/meeting")
def kortex_meeting(body: MeetingIn):
    """Two staff members answer each other on a topic, then the CEO decides."""
    topic = (body.topic or "").strip()[:400]
    a, b = (body.a or "").strip().lower(), (body.b or "").strip().lower()
    if not topic:
        raise HTTPException(400, "topic required")
    if a not in STAFF or b not in STAFF or a == b:
        raise HTTPException(400, "pick two different staff members")
    turns = []
    try:
        first = model.chat([{"role": "system", "content": AGENT.format(name=STAFF[a]["name"], role=STAFF[a]["role"])},
                            {"role": "user", "content": f"Office meeting about: {topic}\nGive your position in at most 80 words."}],
                           role="chat")
        said_a = (first["message"].get("content") or "").strip()[:800]
        turns.append({"name": STAFF[a]["name"], "role": STAFF[a]["role"], "text": said_a})
        second = model.chat([{"role": "system", "content": AGENT.format(name=STAFF[b]["name"], role=STAFF[b]["role"])},
                             {"role": "user", "content": f"Office meeting about: {topic}\n{STAFF[a]['name']} said: {said_a}\n"
                                                         "Reply to him in at most 80 words: agree, disagree or add a concrete point."}],
                            role="chat")
        said_b = (second["message"].get("content") or "").strip()[:800]
        turns.append({"name": STAFF[b]["name"], "role": STAFF[b]["role"], "text": said_b})
        third = model.chat([{"role": "system", "content": SYNTH.format(master=MASTER["name"])},
                            {"role": "user", "content": f"Topic: {topic}\n{STAFF[a]['name']}: {said_a}\n"
                                                        f"{STAFF[b]['name']}: {said_b}\nDecide in at most 60 words."}],
                           role="chat")
        summary = (third["message"].get("content") or "").strip()[:600]
    except AllProvidersFailed as e:
        raise HTTPException(503, f"all free providers failed: {e}")
    TASKS.append({"id": len(TASKS) + 1, "agent": a, "name": "اجتماع", "task": topic,
                  "status": "done", "output": summary[:600], "at": time.strftime("%H:%M")})
    _persist()
    return {"topic": topic, "turns": turns, "summary": summary, "by": MASTER["name"]}


@api.get("/kortex/promotions")
def kortex_promotions():
    """Who is close to a promotion: three finished tasks per level."""
    rows = []
    for k, v in STAFF.items():
        done = v.get("done", 0)
        rows.append({"key": k, "name": v["name"], "role": v["role"], "done": done,
                     "level": _level(done), "to_next": 3 - (done % 3)})
    rows.sort(key=lambda r: (-r["done"], r["name"]))
    return {"promotions": rows}


@api.get("/kortex/candidates")
def kortex_candidates():
    """Three candidate profiles the office proposes for the next hire."""
    if not CANDIDATES:
        prompt = ("Propose 3 candidates for a small software company. Role must be one of: "
                  + ", ".join(ROLE_NAMES) +
                  ". Each candidate is a young man with an Arabic first name, a role, one short line on what he is "
                  "good at, and a level from 1 to 5. Reply with JSON only: "
                  '{"candidates":[{"name":"...","role":"...","note":"...","level":3}]}')
        try:
            res = model.chat([{"role": "system", "content": "You propose hires for a software company."},
                              {"role": "user", "content": prompt}], role="chat")
            data = _extract_json(res["message"].get("content") or "")
            for c in (data.get("candidates") or [])[:3]:
                name = str(c.get("name") or "").strip()[:20]
                role = str(c.get("role") or "").strip()
                if not name:
                    continue
                CANDIDATES.append({"name": name, "role": role if role in ROLE_NAMES else "Backend",
                                   "note": str(c.get("note") or "").strip()[:140],
                                   "level": max(1, min(5, int(c.get("level") or 1)))})
        except Exception:
            pass
    if not CANDIDATES:
        CANDIDATES.extend([{"name": "Mostafa", "role": "Backend", "note": "APIs بـ FastAPI واختبارات", "level": 3},
                           {"name": "Hazem", "role": "Frontend", "note": "واجهات نضيفة ومتجاوبة", "level": 2},
                           {"name": "Sherif", "role": "DevOps", "note": "Docker و CI/CD", "level": 3}])
    hired = {v["name"].strip().lower() for v in STAFF.values()} | {MASTER["name"].strip().lower()}
    fresh = [c for c in CANDIDATES if c["name"].strip().lower() not in hired]
    return {"candidates": fresh[:3]}


def _level(done):
    """Three finished tasks per level. Level 1 is a new hire."""
    return 1 + done // 3


def _state():
    return {
        "master": MASTER,
        "staff": [dict(v, key=k, level=_level(v.get("done", 0)), done=v.get("done", 0)) for k, v in STAFF.items()],
        "tasks": TASKS[-20:],
        "saved": store.enabled(),
    }


@api.get("/kortex/state")
def kortex_state():
    """Everything the page needs: who works here and what the office has done."""
    return _state()


@api.post("/kortex/hire")
def kortex_hire(body: HireIn):
    name = body.name.strip()[:20]
    if not name:
        raise HTTPException(400, "name required")
    key = name.lower().replace(" ", "")[:12] or "staff"
    base, i = key, 2
    while key in STAFF:
        key, i = f"{base}{i}", i + 1
    STAFF[key] = {"name": name, "role": (body.role or "Research").strip()[:20],
                  "room": (body.room or f"{body.role} Desk").strip()[:24],
                  "emoji": body.emoji or "\U0001F9D1"}
    _persist()
    return _state()


@api.post("/kortex/task")
def kortex_task(body: TaskIn):
    """Give one staff member a task right now and run it."""
    key = (body.agent or "").strip().lower()
    if key not in STAFF:
        raise HTTPException(400, "unknown staff member")
    task = (body.task or "").strip()
    if not task:
        raise HTTPException(400, "task required")
    t = dict(STAFF[key], agent=key, task=task, tool="", tool_input="")
    out = run_agent(t, task, model, "office")
    if out["status"] == "done":
        STAFF[key]["done"] = STAFF[key].get("done", 0) + 1
    TASKS.append({"id": len(TASKS) + 1, "agent": key, "name": STAFF[key]["name"],
                  "task": task, "status": out["status"], "output": out["output"][:600],
                  "at": time.strftime("%H:%M"), "level": _level(STAFF[key].get("done", 0))})
    _persist()
    return {"result": out, "state": _state()}


# --- running code, and handing back the files it wrote -------------------------
class RunIn(_BM):
    code: str
    language: str = "python"
    session_id: str = "anon"


@api.get("/kortex/langs")
def kortex_langs():
    """Which languages can run right now, and where each one runs."""
    return {"languages": sandbox.languages()}


def _owner_key_ok(given):
    """The run endpoint is the owner's, not the public's: it needs the key he holds."""
    want = (os.getenv("OFFICE_KEY") or "").strip()
    return bool(want) and (given or "").strip() == want


@api.post("/kortex/run")
def kortex_run(body: RunIn, x_office_key: str = Header(default="")):
    """Run a short program with hard limits, then hand back any files it wrote."""
    if (os.getenv("ALLOW_RUN") or "") != "1":
        raise HTTPException(403, "code execution is switched off on this server")
    if not _owner_key_ok(x_office_key):
        raise HTTPException(401, "this needs the owner's key")
    if not _rate_ok(body.session_id or "anon"):
        raise HTTPException(429, "too many requests this hour, try again later")
    try:
        result = sandbox.run_code(body.language, body.code)
    except ValueError as e:
        raise HTTPException(400, str(e))
    TASKS.append({"id": len(TASKS) + 1, "agent": "backend",
                  "name": "تشغيل كود " + str(body.language or "python"),
                  "task": (body.code or "").strip()[:120],
                  "status": "done" if result["ok"] else "failed",
                  "output": result["output"][:600], "at": time.strftime("%H:%M")})
    _persist()
    return result


class SaveIn(_BM):
    name: str = "file.md"
    content: str
    session_id: str = "anon"


@api.post("/kortex/savefile")
def kortex_savefile(body: SaveIn):
    """Hand the user a real file to download instead of a wall of chat text."""
    if len(body.content or "") > 200000:
        raise HTTPException(400, "that is too big to hand over; ask for it in parts")
    try:
        saved = sandbox.save_file(body.name, body.content)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return saved


@api.get("/kortex/files/{token}")
def kortex_file(token: str):
    """Download a file the office produced. Kept for an hour."""
    if not re.match(r"^[a-f0-9]{32}$", token or ""):
        raise HTTPException(404, "not found")
    if not os.path.isdir(sandbox.FILES_DIR):
        raise HTTPException(404, "not found")
    for entry in os.listdir(sandbox.FILES_DIR):
        if entry.startswith(token + "__"):
            name = entry.split("__", 1)[1]
            return FileResponse(os.path.join(sandbox.FILES_DIR, entry), filename=name)
    zip_path = os.path.join(sandbox.FILES_DIR, token + ".zip")
    if os.path.exists(zip_path):
        return FileResponse(zip_path, media_type="application/zip", filename="kortex-files-" + token[:8] + ".zip")
    raise HTTPException(404, "that download is gone; files are kept for an hour")
