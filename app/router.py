"""Model router: tries providers in order and falls through on rate limits/errors.

Every provider speaks the OpenAI chat-completions format, so adding or swapping a
model (free or paid) is a one-line edit in providers/providers.json.
Paid providers are skipped unless ALLOW_PAID=1.
"""
import json
import os
import time
from pathlib import Path

import httpx

CONFIG = Path(__file__).resolve().parent.parent / "providers" / "providers.json"


class AllProvidersFailed(Exception):
    pass


class Router:
    def __init__(self, config_path=CONFIG, env=None, transport=None, clock=time.monotonic):
        self.env = env if env is not None else os.environ
        self.cfg = json.loads(Path(config_path).read_text())["providers"]
        self.transport = transport
        self.clock = clock
        self.cooldown = {}   # (provider, model) -> monotonic time when usable again
        self.dead = set()    # (provider, model) with bad key or unknown model
        self.stats = {}      # (provider, model) -> {"ok": n, "fail": n}
        self.extra = {}      # provider name -> free model ids found at runtime
        self._extra_at = -1e9

    def _allowed(self, p):
        if not self.env.get(p["key_env"]):
            return False
        return p["tier"] == "free" or self.env.get("ALLOW_PAID") == "1"

    def candidates(self, role):
        self._discover()
        out = []
        for p in self.cfg:
            if not self._allowed(p):
                continue
            for m in p["models"].get(role, []):
                k = (p["name"], m)
                if k in self.dead or self.cooldown.get(k, 0) > self.clock():
                    continue
                out.append((p, m))
        if self.extra:
            for p in self.cfg:
                for m in self.extra.get(p["name"], []):
                    k = (p["name"], m)
                    if k in self.dead or self.cooldown.get(k, 0) > self.clock():
                        continue
                    if not any(k == (pp["name"], mm) for pp, mm in out):
                        out.append((p, m))
        # free providers first, paid only after (config order otherwise preserved)
        out.sort(key=lambda pm: pm[0]["tier"] != "free")
        return out

    def _discover(self):
        """Ask each provider with a discovery flag which models it offers, so a busy model is not the end."""
        now = self.clock()
        if now - self._extra_at < 600:
            return
        self._extra_at = now
        for p in self.cfg:
            if not p.get("discover") or not self._allowed(p):
                continue
            try:
                with httpx.Client(transport=self.transport, timeout=12) as c:
                    r = c.get(p["base_url"].rstrip("/") + "/models",
                              headers={"Authorization": "Bearer " + self.env[p["key_env"]]})
                if r.status_code != 200:
                    continue
                ids = []
                for m in (r.json() or {}).get("data", []):
                    mid = str(m.get("id") or "")
                    price = m.get("pricing") or {}
                    free = (mid.endswith(":free") or p.get("all_free")
                            or str(price.get("prompt")) in ("0", "0.0", "None"))
                    if mid and free and mid not in ids:
                        ids.append(mid)
                ids.sort(key=len)
                if ids:
                    self.extra[p["name"]] = ids[:5]
            except Exception:
                continue

    def status(self):
        rows = []
        for p in self.cfg:
            rows.append({"provider": p["name"], "tier": p["tier"], "key_set": bool(self.env.get(p["key_env"])),
                         "enabled": self._allowed(p), "models": p["models"]})
        return rows

    def _mark(self, k, ok):
        s = self.stats.setdefault(k, {"ok": 0, "fail": 0})
        s["ok" if ok else "fail"] += 1

    def chat(self, messages, role="code", tools=None, timeout=90, **extra):
        errors = []
        for attempt in range(3):
            done, rate_limited = self._attempt(messages, role, tools, timeout, extra, errors)
            if done is not None:
                return done
            if not rate_limited or attempt == 2:
                break
            # every model was busy: let the cooldowns go and try once more
            self.cooldown.clear()
            time.sleep(0.6 * (attempt + 1))
        raise AllProvidersFailed("; ".join(errors[-6:]) or "no provider enabled (set at least one API key)")

    def _attempt(self, messages, role, tools, timeout, extra, errors):
        rate_limited = False
        for p, model in self.candidates(role):
            k = (p["name"], model)
            body = {"model": model, "messages": messages, **extra}
            if tools:
                body["tools"] = tools
            try:
                with httpx.Client(transport=self.transport, timeout=timeout) as c:
                    r = c.post(p["base_url"].rstrip("/") + "/chat/completions", json=body,
                               headers={"Authorization": "Bearer " + self.env[p["key_env"]]})
            except httpx.HTTPError as e:
                self.cooldown[k] = self.clock() + 30
                self._mark(k, False)
                errors.append(f"{k}: network {type(e).__name__}")
                continue
            if r.status_code == 200:
                try:
                    msg = r.json()["choices"][0]["message"]
                except (KeyError, IndexError, ValueError):
                    self.cooldown[k] = self.clock() + 30
                    self._mark(k, False)
                    errors.append(f"{k}: bad response shape")
                    continue
                self._mark(k, True)
                return {"provider": p["name"], "model": model, "message": msg}, rate_limited
            self._mark(k, False)
            errors.append(f"{k}: HTTP {r.status_code}")
            if r.status_code == 429:
                rate_limited = True
                wait = r.headers.get("retry-after", "")
                self.cooldown[k] = self.clock() + (float(wait) if wait.replace(".", "", 1).isdigit() else 60)
            elif r.status_code in (401, 403, 404):
                self.dead.add(k)  # bad key / unknown model: stop retrying until restart
            else:
                self.cooldown[k] = self.clock() + 30
        return None, rate_limited
