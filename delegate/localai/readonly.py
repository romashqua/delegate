"""A read-only `claude -p` on a local backend's review slot: shared by scouts and `ask`."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .claude_cli import READ_TOOLS, ClaudeReply, find_claude, run_claude, worker_argv, worker_env
from .claude_settings import ask_settings, write_settings
from .config import ClusterConfig, load_key
from .errors import DelegateError
from .paths import worker_config_root
from .slots import Ticket, capacity, hold_slot


@dataclass(frozen=True)
class ReadOnlyResult:
    backend: str
    model: str
    reply: ClaudeReply


def read_only_call(cfg: ClusterConfig, candidates: tuple[str, ...], cwd: Path, system: str, prompt: str,
                   label: str, purpose: str, timeout_s: float, env: Mapping[str, str], log_path: Path) -> ReadOnlyResult:
    """Tools Read,Glob,Grep only, no session kept; waits for a free review slot (raises SlotTimeout)."""
    ticket = Ticket(label, str(cwd), "review", candidates, os.getpid(), time.time(), purpose)
    with hold_slot(capacity(cfg.backends, "review"), candidates, "review", ticket, max_wait_s=timeout_s) as name:
        backend = cfg.get(name)
        if backend is None:
            raise DelegateError(f"{name} нет в cluster.env")
        config_dir = worker_config_root() / "read-only"
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        settings = write_settings(config_dir / "settings.json", ask_settings())
        argv = worker_argv(find_claude(cfg.claude_bin), settings, system, tools=READ_TOOLS, persist=False)
        child_env = worker_env(env, backend, load_key(backend.key_file), config_dir, timeout_s)
        reply = run_claude(argv, child_env, cwd, prompt, timeout_s, log_path)
    return ReadOnlyResult(name, backend.model, reply)
