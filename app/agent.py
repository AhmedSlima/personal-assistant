"""Coding agent loop: plan -> write files -> run tests -> fix -> finish."""
import json
from pathlib import Path

from .router import Router
from .tools import SCHEMAS, Sandbox

SYSTEM = (
    "You are a senior software engineer building a system for the user. First write a short PLAN.md "
    "splitting the system into parts. Then write code file by file, add tests, run them with the run tool "
    "and fix failures. Keep going until tests pass, then call finish with a short summary in the user's language. "
    "Never print or request secrets."
)


def run_task(user_id, project, request, router=None, data_dir="data", max_steps=40):
    router = router or Router()
    sb = Sandbox(Path(data_dir) / "users" / user_id / "projects" / project)  # per-user isolation
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": request}]
    used = set()
    for _ in range(max_steps):
        res = router.chat(messages, role="code", tools=SCHEMAS)
        used.add(f"{res['provider']}/{res['model']}")
        msg = res["message"]
        messages.append({k: v for k, v in msg.items() if v is not None})
        calls = msg.get("tool_calls") or []
        if not calls:
            return {"done": True, "summary": msg.get("content") or "", "models": sorted(used), "path": str(sb.root)}
        for c in calls:
            fn = c["function"]
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = {}
            out = sb.call(fn["name"], args)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": str(out)})
            if fn["name"] == "finish":
                return {"done": True, "summary": out, "models": sorted(used), "path": str(sb.root)}
    return {"done": False, "summary": "reached step limit", "models": sorted(used), "path": str(sb.root)}
