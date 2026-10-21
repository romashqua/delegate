"""Scout: a cheap local model (mac, then gpu, then lenovo; never nvidia) explores the code read-only and writes
a context brief (<= 1500 words), so the expensive worker or planner starts from distilled facts."""
from __future__ import annotations

from pathlib import Path
from typing import Mapping

from .backends import Probe
from .config import ClusterConfig
from .errors import DelegateError
from .procs import write_private
from .prompts import SCOUT_SYSTEM
from .readonly import read_only_call
from .selection import local_candidates
from .state import RunRequest, ScoutView
from .textcap import cap_words

MAX_BRIEF_WORDS = 1500


def scout_enabled(request: RunRequest) -> bool:
    return request.scout == "on" or (request.scout == "auto" and request.size == "big")


def scout_brief(cfg: ClusterConfig, probes: Mapping[str, Probe], cwd: Path, task: str, label: str,
                timeout_s: float, env: Mapping[str, str], log_dir: Path, brief_path: Path) -> tuple[ScoutView, str]:
    candidates = tuple(p.name for p in local_candidates(probes))
    if not candidates:
        return ScoutView("", "", 0.0, False, "нет живого mac, gpu или lenovo для разведки"), ""
    try:
        result = read_only_call(cfg, candidates, cwd, SCOUT_SYSTEM, task, label, "scout", timeout_s, env,
                                log_dir / "scout.log")
    except DelegateError as exc:
        return ScoutView("", "", 0.0, False, str(exc)[:300]), ""
    reply = result.reply
    brief = cap_words(reply.text, MAX_BRIEF_WORDS) if reply.ok else ""
    if brief:
        write_private(brief_path, brief + "\n")
    error = None if brief else (reply.error or "пустой бриф")
    return ScoutView(result.backend, result.model, reply.seconds, bool(brief), error), brief
