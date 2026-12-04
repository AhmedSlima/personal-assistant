"""Run a short piece of Python for a staff member, safely enough for a free box.

What it does:
- runs the code in its own process, in an empty folder, with a clean environment
  (no API keys, no WhatsApp tokens, nothing from this app's environment)
- hard limits: 6 seconds of wall clock, 256 MB of memory, 8 MB of files, 3 KB of output
- the code cannot open network connections or start other programs

What it does not do: it is not a real security sandbox. It stops accidents and
obvious abuse, not a determined attacker. That is why it stays behind the
hourly limit and the ALLOW_RUN switch.
"""
import os
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile

TIMEOUT = 6            # seconds of wall clock
MEMORY = 256 * 1024 * 1024
FILE_CAP = 8 * 1024 * 1024
OUTPUT_CAP = 3000
MAX_CODE = 6000
FILES_DIR = os.path.join(tempfile.gettempdir(), "kortex_files")
KEEP_SECONDS = 3600

# Imported first inside the child, before the user's code runs.
_GUARD = '''
import builtins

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


def _limits():  # runs in the child before exec
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (TIMEOUT, TIMEOUT + 1))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_CAP, FILE_CAP))
    try:
        resource.setrlimit(resource.RLIMIT_NPROC, (32, 32))
    except Exception:
        pass


def _cleanup_old():
    try:
        now = time.time()
        for name in os.listdir(FILES_DIR):
            p = os.path.join(FILES_DIR, name)
            if now - os.path.getmtime(p) > KEEP_SECONDS:
                os.remove(p)
    except Exception:
        pass


def run_python(code):
    """Run code once. Returns {ok, exit, output, files, download}."""
    code = (code or "").strip()
    if not code:
        raise ValueError("no code given")
    if len(code) > MAX_CODE:
        raise ValueError(f"code is longer than {MAX_CODE} characters")

    work = tempfile.mkdtemp(prefix="kortex-run-")
    with open(os.path.join(work, "sitecustomize.py"), "w") as f:
        f.write(_GUARD)
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": work,
        "TMPDIR": work,
        "LANG": "C.UTF-8",
        "PYTHONPATH": work,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }
    started = time.time()
    timed_out = False
    try:
        p = subprocess.run([sys.executable, "-B", "-c", code], cwd=work, env=env,
                           capture_output=True, text=True, timeout=TIMEOUT,
                           preexec_fn=_limits)
        out, err, rc = p.stdout, p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        timed_out = True
        out = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = (e.stderr or b"").decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        rc = -1
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError(f"could not start the runner: {type(e).__name__}") from None

    took = round(time.time() - started, 2)
    produced, total = [], 0
    for root, _dirs, names in os.walk(work):
        for n in sorted(names):
            if n in ("sitecustomize.py",) or n.endswith(".pyc"):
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

    download = None
    files = [rel for rel, _ in produced]
    if produced:
        os.makedirs(FILES_DIR, exist_ok=True)
        _cleanup_old()
        token = uuid.uuid4().hex
        zpath = os.path.join(FILES_DIR, token + ".zip")
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for rel, full in produced:
                z.write(full, rel)
        download = {"token": token, "path": f"/kortex/files/{token}", "bytes": total}
    shutil.rmtree(work, ignore_errors=True)

    text = (out or "")
    if err:
        text += ("\n" if text else "") + err
    if timed_out:
        text += f"\n[stopped after {TIMEOUT} seconds]"
    if len(text) > OUTPUT_CAP:
        text = text[:OUTPUT_CAP] + "\n[output cut]"
    return {"ok": (rc == 0 and not timed_out), "exit": rc, "seconds": took,
            "output": text.strip(), "files": files, "download": download}


def save_file(name, content):
    """Save text the user asked for as a real download. Kept for an hour."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "file").strip())[:60].strip("-")
    stem, ext = os.path.splitext(safe)
    if not stem.strip("._-"):
        stem = "file"
    safe = stem + (ext if ext else ".md")
    body = (content or "").encode("utf-8")[:FILE_CAP]
    if not body:
        raise ValueError("nothing to save")
    os.makedirs(FILES_DIR, exist_ok=True)
    _cleanup_old()
    token = uuid.uuid4().hex
    with open(os.path.join(FILES_DIR, token + "__" + safe), "wb") as f:
        f.write(body)
    return {"token": token, "name": safe, "path": f"/kortex/files/{token}", "bytes": len(body)}
