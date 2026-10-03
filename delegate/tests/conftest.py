"""Fakes for the cluster: Anthropic-style HTTP backends, a scripted `claude` binary, temp git repos."""
import json
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

GOOD_BODY = "def add(a, b):\n    return a + b\n"
BAD_BODY = "def add(a, b):\n    return a - b\n"
TEST_CMD = f'{sys.executable} -c "import calc, sys; sys.exit(0 if calc.add(2, 3) == 5 else 1)"'
OK_REVIEW = '{"verdict": "ok", "issues": []}'

FAKE_CLAUDE = f"""#!{sys.executable}
import fcntl, json, os, pathlib, sys, time, uuid
HERE = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
prompt = sys.stdin.read()
role = "worker" if os.environ.get("ANTHROPIC_BASE_URL") else "claude"
if role == "worker" and "Scout request (local-ai)" in prompt:
    role = "scout"
elif role == "worker" and "Codebase question from the architect" in prompt:
    role = "ask"
with open(HERE / "fake_claude.lock", "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    control_path, state_path = HERE / "fake_claude.json", HERE / "fake_claude.state.json"
    control = json.loads(control_path.read_text()) if control_path.exists() else {{}}
    state = json.loads(state_path.read_text()) if state_path.exists() else {{}}
    used = state.setdefault(role, [])
    steps = control.get(role, [])
    index = next((i for i, s in enumerate(steps) if i not in used and s.get("match", "") in prompt), None)
    step = steps[index] if index is not None else {{}}
    if index is not None:
        used.append(index)
    state_path.write_text(json.dumps(state))
    with open(HERE / "fake_claude.calls.jsonl", "a") as log:
        log.write(json.dumps({{"role": role, "argv": args, "cwd": os.getcwd(), "env": dict(os.environ),
                              "stdin": prompt, "step": index}}) + "\\n")
for rel, content in step.get("write", {{}}).items():
    path = pathlib.Path(rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
for rel in step.get("delete", []):
    pathlib.Path(rel).unlink()
for rel, target in step.get("symlink", {{}}).items():
    os.symlink(target, rel)
time.sleep(step.get("sleep", 0))  # after the edits: a worker killed at the limit keeps them
if "raw" in step:
    print(step["raw"])
    sys.exit(step.get("exit", 0))
sid = next((args[args.index(flag) + 1] for flag in ("--resume", "--session-id") if flag in args),
           str(uuid.uuid4()))
is_error = step.get("is_error", False)
print(json.dumps({{"type": "result", "subtype": "error_during_execution" if is_error else "success",
                  "is_error": is_error, "result": step.get("result", "done"), "session_id": sid, "num_turns": 1}}))
sys.exit(step.get("exit", 0))
"""


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
         "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True, capture_output=True, text=True,
    ).stdout


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Every test gets its own HOME: state, worktrees and worker config land under tmp_path."""
    path = tmp_path / "home"
    path.mkdir()
    (path / ".gitconfig").write_text("[user]\n\tname = Owner\n\temail = owner@example.com\n[commit]\n\tgpgsign = false\n")
    monkeypatch.setenv("HOME", str(path))
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    return path


@pytest.fixture(autouse=True)
def fresh_stop_flag(monkeypatch):
    """procs.stop_all() is process-wide; a test that triggers it must not stop the following tests."""
    from localai import procs

    monkeypatch.setattr(procs, "_STOPPING", threading.Event())


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "calc.py").write_text("def add(a, b):\n    raise NotImplementedError\n")
    (root / "README.md").write_text("demo\n")
    (root / ".gitignore").write_text("*.log\nsecret.txt\n")
    (root / "docs").mkdir()
    (root / "docs" / "design.md").write_text("add returns the sum\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "init")
    return root.resolve()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        server = self.server
        server.requests.append({"method": "GET", "path": self.path, "headers": dict(self.headers)})
        if self.path in ("/health", "/health/liveliness"):
            self._send({"status": "ok"}, server.health_code)
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        server = self.server
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        server.requests.append({"method": "POST", "path": self.path, "headers": dict(self.headers), "body": body})
        reply = server.replies.pop(0) if server.replies else server.reply
        if isinstance(reply, int):
            self._send({"error": "boom"}, reply)
        else:
            self._send({"content": [{"type": "thinking", "thinking": "{draft"}, {"type": "text", "text": reply}]})

    def _send(self, payload, code=200):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class FakeBackend(ThreadingHTTPServer):
    def __init__(self, reply, health_code=200):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.reply = reply
        self.replies = []
        self.health_code = health_code
        self.requests = []

    @property
    def host_port(self):
        return f"127.0.0.1:{self.server_address[1]}"

    @property
    def url(self):
        return f"http://{self.host_port}"

    def posts(self):
        return [r for r in self.requests if r["method"] == "POST"]


@pytest.fixture
def fake_backend():
    servers = []

    def start(reply=OK_REVIEW, health_code=200):
        server = FakeBackend(reply, health_code)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def dead_host_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"127.0.0.1:{port}"


class FakeClaude:
    def __init__(self, bin_dir: Path):
        self.bin_dir = bin_dir
        self.path = bin_dir / "claude"

    def program(self, worker=(), claude=(), scout=(), ask=()):
        roles = {"worker": list(worker), "claude": list(claude), "scout": list(scout), "ask": list(ask)}
        (self.bin_dir / "fake_claude.json").write_text(json.dumps(roles))

    def calls(self, role=None):
        log = self.bin_dir / "fake_claude.calls.jsonl"
        if not log.exists():
            return []
        entries = [json.loads(line) for line in log.read_text().splitlines() if line]
        return [e for e in entries if role is None or e["role"] == role]


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = FakeClaude(bin_dir)
    fake.path.write_text(FAKE_CLAUDE)
    fake.path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    fake.program()
    return fake


def write_cluster_env(tmp_path, mac, lenovo=None, nvidia=None, extra=""):
    key = tmp_path / "api_key"
    key.write_text("local-secret-key\n")
    key.chmod(0o600)
    lines = [f"MAC_NODE={mac}", "MAC_MODEL=qwen3.8-27b", f"LOCAL_AI_KEY_FILE={key}"]
    if lenovo:
        lines += [f"LENOVO_NODE={lenovo}", "LENOVO_MODEL=qwen3.8-flash-next"]
    if nvidia:
        lines += [f"NVIDIA_PROXY={nvidia}", "NVIDIA_MODEL=glm"]
    path = tmp_path / "cluster.env"
    path.write_text("\n".join(lines) + "\n" + extra)
    return path


@pytest.fixture
def spec_file(tmp_path):
    path = tmp_path / "spec.md"
    path.write_text("Implement add(a, b) in calc.py: return the sum.\n", encoding="utf-8")
    return path
