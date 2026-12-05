"""Run a short program for a staff member, safely enough for a free box.

Two layers:
- local runtimes on this service: Python always, JavaScript when node is present,
  Bash when a network namespace can be opened for it. Each run gets its own empty
  folder, a clean environment (no keys, no tokens), a hard time limit, a memory
  cap, no network, and a cap on output and on the files it may write.
- other languages go to Judge0's free public runner (ce.judge0.com), which needs
  no key. That code leaves this server; it never sees our environment either.

This is not a real security sandbox: it stops accidents and obvious abuse, not a
determined attacker. That is why it stays behind the hourly limit and ALLOW_RUN.
"""
import functools
import json
import os
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile

TIMEOUT = 6            # seconds of wall clock
MEMORY = 256 * 1024 * 1024
FILE_CAP = 8 * 1024 * 1024
OUTPUT_CAP = 3000
MAX_CODE = 20000
FILES_DIR = os.path.join(tempfile.gettempdir(), "kortex_files")
KEEP_SECONDS = 3600
JUDGE0 = "https://ce.judge0.com"

LOCAL_LABELS = {"python": "Python", "javascript": "JavaScript", "bash": "Bash"}
EXTERNAL = [("cpp", "C++", "54"), ("java", "Java", "62"), ("php", "PHP", "68"),
            ("go", "Go", "60"), ("rust", "Rust", "73"), ("csharp", "C#", "51")]
# If this host cannot isolate a local run, Python still works on the outside runner.
FALLBACK = [("python", "Python", "71")]

# Every local run goes through this: its own pid, mount and network namespace with a
# fresh /proc, so a run cannot see the app process, its environment or its mounts.
# Hosts differ in which flags they allow, so each candidate is proved with a probe
# before it is used; if none of them works, nothing runs on this server at all.
ISOLATE = None
_ISOLATE_TRIED = False
_CANDIDATES = [
    ["unshare", "-rpf", "-n", "--propagation", "unchanged", "--mount-proc", "--"],
    ["unshare", "-rpf", "-n", "--mount-proc", "--"],
    ["unshare", "-pf", "-n", "--mount-proc", "--"],
]
_LOCAL = None
_EXTERNAL_IDS = None
_EXTERNAL_AT = -1e9

_PY_GUARD = '''
def _blocked(*a, **k):
    raise PermissionError("network and other programs are off in this sandbox")

try:
    import socket
    socket.socket = _blocked
    socket.create_connection = _blocked
    socket.getaddrinfo = _blocked
except Exception:
    pass
try:
    import subprocess
    subprocess.Popen = _blocked
    subprocess.run = _blocked
    subprocess.call = _blocked
    subprocess.check_output = _blocked
except Exception:
    pass
try:
    import os
    os.system = _blocked
    os.execv = _blocked
    os.execve = _blocked
    os.fork = _blocked
except Exception:
    pass
'''

_JS_GUARD = '''
function blocked() { throw new Error("network is off in this sandbox"); }
for (const mod of ["net", "tls", "dns", "http", "https", "dgram"]) {
  try { const m = require(mod);
    for (const k of ["connect", "createConnection", "request", "get", "lookup", "resolve", "createSocket"]) {
      if (typeof m[k] === "function") m[k] = blocked;
    }
  } catch (e) {}
}
'''


def _limits(light=False):  # runs in the child before exec
    if not light:   # node reserves a huge address space and needs its own threads
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (TIMEOUT, TIMEOUT + 1))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_CAP, FILE_CAP))


def _probe(cmd):
    """Prove this wrapper really hides the app process from the run.

    Inside the wrapper, /proc/1 must be the run's own first process: it has the
    child's marker and none of the app's own environment names.
    """
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "KORTEX_PROBE": "child"}
    parent_only = [k for k in os.environ if k not in env and len(k) > 3]
    try:
        p = subprocess.run(cmd + ["sh", "-c", "cat /proc/1/environ 2>/dev/null; echo; echo PROBE-OK"],
                           capture_output=True, timeout=8, env=env)
    except Exception:
        return False
    out = p.stdout.decode(errors="replace")
    if "PROBE-OK" not in out or "KORTEX_PROBE=child" not in out:
        return False
    return not any((name + "=") in out for name in parent_only)


def isolation():
    """The wrapper that actually isolates a run on this host, or None if none does."""
    global ISOLATE, _ISOLATE_TRIED
    if _ISOLATE_TRIED:
        return ISOLATE
    _ISOLATE_TRIED = True
    if not shutil.which("unshare"):
        ISOLATE = None
        return None
    for cand in _CANDIDATES:
        if _probe(cand):
            ISOLATE = cand
            break
    return ISOLATE


def local_languages():
    """What this server can actually run itself, right now."""
    global _LOCAL
    if _LOCAL is None:
        found = []
        if isolation():
            found.append("python")
            if shutil.which("node"):
                found.append("javascript")
            if shutil.which("bash"):
                found.append("bash")
        _LOCAL = found
    return _LOCAL


def _external_ids():
    """Judge0's current language ids, refreshed hourly. Falls back to known ids."""
    global _EXTERNAL_IDS, _EXTERNAL_AT
    now = time.time()
    if _EXTERNAL_IDS is not None and now - _EXTERNAL_AT < 3600:
        return _EXTERNAL_IDS
    ids = {key: fid for key, _label, fid in EXTERNAL + FALLBACK}
    try:
        with urllib.request.urlopen(JUDGE0 + "/languages", timeout=15) as r:
            rows = json.loads(r.read().decode() or "[]")
        for key, label, _fid in EXTERNAL + FALLBACK:
            for row in rows:
                if str(row.get("name", "")).lower().startswith(label.lower() + " "):
                    ids[key] = str(row["id"])
                    break
    except Exception:
        pass
    _EXTERNAL_IDS, _EXTERNAL_AT = ids, now
    return ids


def languages():
    """The picker: what runs here, and what runs on the outside free runner."""
    out = [{"key": k, "label": LOCAL_LABELS[k], "where": "server"} for k in local_languages()]
    ids = _external_ids()
    here = set(local_languages())
    for key, label, _fid in EXTERNAL:
        if key in ids:
            out.append({"key": key, "label": label, "where": "judge0"})
    if "python" not in here and "python" in ids:
        out.append({"key": "python", "label": "Python", "where": "judge0"})
    return out


def _cleanup_old():
    try:
        now = time.time()
        for name in os.listdir(FILES_DIR):
            p = os.path.join(FILES_DIR, name)
            if now - os.path.getmtime(p) > KEEP_SECONDS:
                os.remove(p)
    except Exception:
        pass


def _collect(work, timed_out, took):
    produced, total = [], 0
    for root, _dirs, names in os.walk(work):
        for n in sorted(names):
            if n in ("sitecustomize.py", "guard.js", "main.js", "script.sh") or n.endswith(".pyc"):
                continue
            full = os.path.join(root, n)
            rel = os.path.relpath(full, work)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            if total + size > FILE_CAP:
                continue
            total += size
            produced.append((rel, full))
    files = [rel for rel, _ in produced]
    download = None
    if produced:
        os.makedirs(FILES_DIR, exist_ok=True)
        _cleanup_old()
        token = uuid.uuid4().hex
        with zipfile.ZipFile(os.path.join(FILES_DIR, token + ".zip"), "w", zipfile.ZIP_DEFLATED) as z:
            for rel, full in produced:
                z.write(full, rel)
        download = {"token": token, "path": f"/kortex/files/{token}", "bytes": total}
    return files, download


def _run_local(language, code):
    work = tempfile.mkdtemp(prefix="kortex-run-")
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": work, "TMPDIR": work,
           "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}
    if language == "python":
        open(os.path.join(work, "sitecustomize.py"), "w").write(_PY_GUARD)
        env["PYTHONPATH"] = work
        cmd = [sys.executable, "-B", "-c", code]
    elif language == "javascript":
        open(os.path.join(work, "guard.js"), "w").write(_JS_GUARD)
        open(os.path.join(work, "main.js"), "w").write(code)
        env["NODE_OPTIONS"] = "--require " + os.path.join(work, "guard.js") + " --max-old-space-size=128"
        cmd = ["node", "main.js"]
    elif language == "bash":
        open(os.path.join(work, "script.sh"), "w").write(code)
        cmd = ["bash", "script.sh"]
    else:
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError("that language does not run on this server")

    wrap = isolation()
    if not wrap:
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError("this server cannot isolate a run right now, so it refused to run it")
    cmd = wrap + cmd
    started = time.time()
    timed_out = False
    try:
        p = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=TIMEOUT,
                           preexec_fn=functools.partial(_limits, language == "javascript"))
        out, err, rc = p.stdout, p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        timed_out = True
        dec = lambda v: (v or b"").decode(errors="replace") if isinstance(v, bytes) else (v or "")  # noqa: E731
        out, err, rc = dec(e.stdout), dec(e.stderr), -1
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError(f"could not start the runner: {type(e).__name__}") from None
    took = round(time.time() - started, 2)
    if not timed_out and rc != 0 and "unshare" in (err or "") and "Operation not permitted" in (err or ""):
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError("this server cannot isolate a run right now, so it refused to run it")
    files, download = _collect(work, timed_out, took)
    shutil.rmtree(work, ignore_errors=True)

    text = out or ""
    if err:
        text += ("\n" if text else "") + err
    if timed_out:
        text += f"\n[stopped after {TIMEOUT} seconds]"
    if len(text) > OUTPUT_CAP:
        text = text[:OUTPUT_CAP] + "\n[output cut]"
    return {"ok": rc == 0 and not timed_out, "exit": rc, "seconds": took, "where": "server",
            "output": text.strip(), "files": files, "download": download}


def _run_judge0(language, code):
    ids = _external_ids()
    if language not in ids:
        raise ValueError("that language is not available right now")
    body = {"source_code": code, "language_id": int(ids[language]),
            "cpu_time_limit": TIMEOUT, "wall_time_limit": TIMEOUT + 4,
            "memory_limit": MEMORY // 1024}
    req = urllib.request.Request(JUDGE0 + "/submissions?base64_encoded=false&wait=true",
                                 data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "kortex-office/1.0 (+https://ahmedslima.github.io/personal-assistant/)")
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise ValueError(f"the outside runner answered {e.code}") from None
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"could not reach the outside runner: {type(e).__name__}") from None
    took = round(time.time() - started, 2)
    status = (data.get("status") or {}).get("description") or ""
    text = data.get("stdout") or ""
    for part in (data.get("compile_output"), data.get("stderr"), data.get("message")):
        if part:
            text += ("\n" if text else "") + part
    if not text:
        text = status or "(no output)"
    if len(text) > OUTPUT_CAP:
        text = text[:OUTPUT_CAP] + "\n[output cut]"
    ok = status == "Accepted"
    return {"ok": ok, "exit": 0 if ok else 1, "seconds": took, "where": "judge0",
            "output": text.strip(), "files": [], "download": None}


def run_code(language, code):
    """Run one program in the chosen language. Returns {ok, exit, seconds, where, output, files, download}."""
    code = (code or "").strip()
    if not code:
        raise ValueError("no code given")
    if len(code) > MAX_CODE:
        raise ValueError(f"code is longer than {MAX_CODE} characters")
    language = (language or "python").strip().lower()
    if language in local_languages():
        return _run_local(language, code)
    return _run_judge0(language, code)


def run_python(code):
    return run_code("python", code)


def save_file(name, content):
    """Save text the user asked for as a real download. Kept for an hour."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "file").strip())[:60].strip("-")
    stem, ext = os.path.splitext(safe)
    if not stem.strip("._-") or stem.startswith("."):
        stem = "file"
    if not re.match(r"^\.[A-Za-z0-9]{1,8}$", ext or ""):
        ext = ".md"
    safe = stem + ext
    body = (content or "").encode("utf-8")[:FILE_CAP]
    if not body:
        raise ValueError("nothing to save")
    os.makedirs(FILES_DIR, exist_ok=True)
    _cleanup_old()
    token = uuid.uuid4().hex
    with open(os.path.join(FILES_DIR, token + "__" + safe), "wb") as f:
        f.write(body)
    return {"token": token, "name": safe, "path": f"/kortex/files/{token}", "bytes": len(body)}
