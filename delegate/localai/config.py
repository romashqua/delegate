"""Cluster settings from cluster.env: the free worker backends (gpu, mac, lenovo, nvidia), models and slots."""
from __future__ import annotations

import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .errors import DelegateError

DEFAULT_ENV_FILE = Path(__file__).resolve().parents[2] / "cluster.env"
DEFAULT_KEY_FILE = "~/.config/local-ai/api_key"
VAR_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
HOST_PORT = re.compile(r"([A-Za-z0-9.\-]+):(\d{1,5})")
MODEL_NAME = re.compile(r"[A-Za-z0-9._:/\-]{1,200}")
MAX_KEY_CHARS = 4096
# Local nodes: total llama-server slots (-np); one is kept for review/ask/scout. nvidia: worker count.
DEFAULT_SLOTS = {"gpu": 1, "mac": 2, "lenovo": 2, "nvidia": 2}
MAX_SLOTS = 8
# Local llama-server nodes in cluster.env, (name, variable prefix); gpu is the RTX 4090 server.
LOCAL_NODES = (("gpu", "GPU"), ("mac", "MAC"), ("lenovo", "LENOVO"))
LOCAL_REVIEW_SLOTS = 1
# <NAME>_CTX: tokens one request may hold on the node (llama-server --ctx-size per slot)
MIN_CTX, MAX_CTX = 4096, 4_194_304


@dataclass(frozen=True)
class Backend:
    name: str  # gpu | mac | lenovo (local llama-server) | nvidia (LiteLLM -> NVIDIA Build, cloud)
    base_url: str
    model: str
    key_file: Path
    cloud: bool
    health_path: str
    worker_slots: int = 1  # concurrent workers
    review_slots: int = 1  # concurrent reviews, asks and scouts
    context: int | None = None  # request window; None — Claude Code's own guess (200k for an unknown model)


@dataclass(frozen=True)
class ClusterConfig:
    backends: tuple[Backend, ...]
    claude_bin: str | None
    env_file: Path | None = None  # the worker's test wrapper (worker_test.py) reloads the config from it

    def get(self, name: str) -> Backend | None:
        return next((b for b in self.backends if b.name == name), None)


def parse_env(text: str) -> dict[str, str]:
    lines = [line.strip() for line in text.splitlines()]
    meaningful = [line for line in lines if line and not line.startswith("#")]
    bad = [line for line in meaningful if "=" not in line]
    if bad:
        raise DelegateError(f"строка без '=' в cluster.env: {bad[0]!r}")
    pairs = [(key.strip(), value.strip().strip("'\"")) for key, value in (line.split("=", 1) for line in meaningful)]
    wrong = [key for key, _ in pairs if not VAR_NAME.fullmatch(key)]
    if wrong:
        raise DelegateError(f"недопустимое имя переменной в cluster.env: {wrong[0]!r}")
    return dict(pairs)


def _host_port(env: Mapping[str, str], var: str) -> str:
    match = HOST_PORT.fullmatch(env[var])
    if not match or not 0 < int(match.group(2)) < 65536:
        raise DelegateError(f"{var}: нужен формат host:port, получено {env[var]!r}")
    return f"http://{env[var]}"


def _model(env: Mapping[str, str], var: str) -> str:
    if not MODEL_NAME.fullmatch(env[var]):
        raise DelegateError(f"{var}: недопустимое имя модели {env[var]!r}")
    return env[var]


def _slots(env: Mapping[str, str], name: str, cloud: bool) -> tuple[int, int]:
    """(worker slots, review slots) from <NAME>_SLOTS."""
    var = f"{name.upper()}_SLOTS"
    raw = env.get(var, str(DEFAULT_SLOTS[name]))
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_SLOTS:
        raise DelegateError(f"{var}: нужно целое от 1 до {MAX_SLOTS}, получено {raw!r}")
    total = int(raw)
    if cloud:
        return total, total
    return max(1, total - LOCAL_REVIEW_SLOTS), LOCAL_REVIEW_SLOTS


def _context(env: Mapping[str, str], prefix: str) -> int | None:
    var = f"{prefix}_CTX"
    raw = env.get(var)
    if raw is None:
        return None
    if not raw.isdigit() or not MIN_CTX <= int(raw) <= MAX_CTX:
        raise DelegateError(f"{var}: нужно целое от {MIN_CTX} до {MAX_CTX}, получено {raw!r}")
    return int(raw)


def _require(env: Mapping[str, str], names: tuple[str, ...]) -> bool:
    present = [name for name in names if env.get(name)]
    if present and len(present) != len(names):
        missing = [name for name in names if not env.get(name)]
        raise DelegateError(f"в cluster.env не заданы: {', '.join(missing)}")
    return bool(present)


def _local_backends(env: Mapping[str, str], key_file: Path) -> list[Backend]:
    found = []
    for name, prefix in LOCAL_NODES:
        if _require(env, (f"{prefix}_NODE", f"{prefix}_MODEL")):
            url = _host_port(env, f"{prefix}_NODE")
            model = _model(env, f"{prefix}_MODEL")
            found.append(Backend(name, url, model, key_file, False, "/health", *_slots(env, name, False),
                                 context=_context(env, prefix)))
    if _require(env, ("NVIDIA_PROXY", "NVIDIA_MODEL")):
        url = _host_port(env, "NVIDIA_PROXY")
        model = _model(env, "NVIDIA_MODEL")
        found.append(Backend("nvidia", url, model, key_file, True, "/health/liveliness", *_slots(env, "nvidia", True)))
    return found


def load_config(path: Path = DEFAULT_ENV_FILE) -> ClusterConfig:
    if not path.is_file():
        raise DelegateError(f"нет {path}: скопируй cluster.env.example в cluster.env")
    try:
        env = parse_env(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise DelegateError(f"не читается {path}: {exc}") from exc
    key_file = Path(env.get("LOCAL_AI_KEY_FILE") or DEFAULT_KEY_FILE).expanduser()
    backends = _local_backends(env, key_file)
    if not any(not b.cloud for b in backends):
        raise DelegateError(
            f"в {path} нужен хотя бы один локальный узел: GPU_NODE/GPU_MODEL, MAC_NODE/MAC_MODEL или LENOVO_NODE/LENOVO_MODEL"
        )
    claude_bin = str(Path(env["CLAUDE_BIN"]).expanduser()) if env.get("CLAUDE_BIN") else None
    return ClusterConfig(tuple(backends), claude_bin, path.resolve())


def load_key(path: Path) -> str:
    """Bearer key for a backend; it is never written to argv, logs or reports."""
    try:
        mode = path.stat().st_mode
        key = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise DelegateError(f"не читается ключ {path}: {exc}") from exc
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise DelegateError(f"ключ {path} доступен другим пользователям: выполни chmod 600 {path}")
    if not key:
        raise DelegateError(f"пустой ключ в {path}")
    if len(key) > MAX_KEY_CHARS or any(ch.isspace() for ch in key):
        raise DelegateError(f"ключ в {path} должен быть одной строкой без пробелов")
    return key
