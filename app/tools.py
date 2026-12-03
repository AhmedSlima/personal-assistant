"""Sandboxed tools the coding agent can call. Everything stays inside one project dir."""
import os
import subprocess
from pathlib import Path

MAX_OUT = 6000
BLOCKED = ("sudo", "rm -rf /", "curl", "wget", "ssh", "scp", "nc ", "git push", "shutdown", "mkfs", ":(){")

SCHEMAS = [
    {"type": "function", "function": {"name": "write_file", "description": "Create or overwrite a file in the project.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "read_file", "description": "Read a file from the project.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "list_files", "description": "List all files in the project.",
     "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "run", "description": "Run a shell command (tests, build) inside the project. No network, 120s limit.",
     "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}, "required": ["cmd"]}}},
    {"type": "function", "function": {"name": "finish", "description": "Call when the task is done, with a short summary.",
     "parameters": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}}},
]


class Sandbox:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _safe(self, rel):
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise ValueError("path escapes the project")
        return p

    def write_file(self, path, content):
        p = self._safe(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return f"wrote {path} ({len(content)} chars)"

    def read_file(self, path):
        return self._safe(path).read_text()[:MAX_OUT * 2]

    def list_files(self):
        return "\n".join(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")
                                if p.is_file() and ".git" not in p.parts)) or "(empty)"

    def run(self, cmd):
        if os.environ.get("ALLOW_RUN") != "1":
            return "command execution is disabled (set ALLOW_RUN=1 to enable)"
        if any(b in cmd for b in BLOCKED):
            return "blocked command"
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.root), "LANG": "C.UTF-8"}  # no secrets
        try:
            r = subprocess.run(cmd, shell=True, cwd=self.root, env=env, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return "timeout after 120s"
        return f"exit {r.returncode}\n" + (r.stdout + r.stderr)[-MAX_OUT:]

    def call(self, name, args):
        try:
            if name == "finish":
                return args.get("summary", "")
            return getattr(self, name)(**args)
        except Exception as e:  # report to the model so it can fix its call
            return f"error: {e}"
