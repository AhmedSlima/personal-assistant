import json

import httpx
import pytest

from app.agent import run_task
from app.router import AllProvidersFailed, Router
from app.tools import Sandbox

ENV = {"GEMINI_API_KEY": "a", "GROQ_API_KEY": "b", "DEEPSEEK_API_KEY": "c"}


def ok(content=None, tool_calls=None):
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content, "tool_calls": tool_calls}}]})


def test_falls_through_on_429_then_succeeds():
    seen = []

    def h(req):
        seen.append(req.url.host)
        return httpx.Response(429, headers={"retry-after": "5"}) if "google" in req.url.host else ok("hi")
    r = Router(env=ENV, transport=httpx.MockTransport(h))
    assert r.chat([{"role": "user", "content": "x"}])["provider"] == "groq"
    assert seen[0].endswith("googleapis.com")
    # gemini is cooling down, so the next call skips it
    seen.clear()
    r.chat([{"role": "user", "content": "x"}])
    assert not any("google" in s for s in seen)


def test_paid_off_by_default_and_on_with_flag():
    t = httpx.MockTransport(lambda req: httpx.Response(500))
    with pytest.raises(AllProvidersFailed) as e:
        Router(env=ENV, transport=t).chat([])
    assert "deepseek" not in str(e.value)
    with pytest.raises(AllProvidersFailed) as e:
        Router(env={**ENV, "ALLOW_PAID": "1"}, transport=t).chat([])
    assert "deepseek" in str(e.value)


def test_no_keys():
    with pytest.raises(AllProvidersFailed):
        Router(env={}).chat([])


def test_bad_key_marked_dead():
    r = Router(env={"GROQ_API_KEY": "b"}, transport=httpx.MockTransport(lambda q: httpx.Response(401)))
    with pytest.raises(AllProvidersFailed):
        r.chat([])
    assert r.candidates("code") == []


def test_sandbox_blocks_escape(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_RUN", "1")
    sb = Sandbox(tmp_path)
    assert "escapes" in sb.call("write_file", {"path": "../x", "content": "1"})
    assert "wrote" in sb.call("write_file", {"path": "a/b.py", "content": "print(1)"})
    assert "exit 0" in sb.call("run", {"cmd": "python3 a/b.py"})
    assert sb.call("run", {"cmd": "curl x"}) == "blocked command"


def test_agent_writes_runs_finishes(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_RUN", "1")
    steps = iter([
        ok(tool_calls=[{"id": "1", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "m.py", "content": "print('ok')"})}}]),
        ok(tool_calls=[{"id": "2", "type": "function", "function": {"name": "run", "arguments": json.dumps({"cmd": "python3 m.py"})}}]),
        ok(tool_calls=[{"id": "3", "type": "function", "function": {"name": "finish", "arguments": json.dumps({"summary": "done"})}}]),
    ])
    r = Router(env={"GROQ_API_KEY": "b"}, transport=httpx.MockTransport(lambda q: next(steps)))
    out = run_task("u1", "p", "build", router=r, data_dir=str(tmp_path))
    assert out["done"] and out["summary"] == "done"
    assert (tmp_path / "users" / "u1" / "projects" / "p" / "m.py").exists()


def test_run_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("ALLOW_RUN", raising=False)
    assert "disabled" in Sandbox(tmp_path).call("run", {"cmd": "echo hi"})
