"""`delegate ask`: read-only codebase Q&A on a local node's review slot (nvidia only when asked for)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Mapping

from .backends import probe_all
from .config import ClusterConfig
from .errors import DelegateError
from .gitops import cloud_enabled
from .paths import ask_log, state_root
from .procs import append_private
from .prompts import ASK_SYSTEM, ask_task
from .readonly import read_only_call
from .selection import ask_candidates
from .slots import SlotTimeout
from .state import new_run_id
from .textcap import cap_words

MAX_QUESTION_CHARS = 4000
MAX_ANSWER_WORDS = 300


def _logged(report: dict, repo: Path) -> dict:
    entry = {"ts": time.time(), "repo": str(repo), **{k: report.get(k) for k in ("status", "backend", "model", "seconds")}}
    append_private(ask_log(), json.dumps(entry, ensure_ascii=False))
    return report


def _empty(status: str, notes: tuple[str, ...]) -> dict:
    return {"status": status, "answer": None, "backend": None, "model": None, "seconds": 0.0, "notes": list(notes)}


def run_ask(cfg: ClusterConfig, repo: Path, question: str, requested: str, timeout_s: float,
            env: Mapping[str, str]) -> dict:
    text = question.strip()
    if not text or len(text) > MAX_QUESTION_CHARS:
        raise DelegateError(f"вопрос пустой или длиннее {MAX_QUESTION_CHARS} символов")
    cloud_on = cloud_enabled(repo)
    usable = [b for b in cfg.backends if (b.name == requested if requested != "auto" else not b.cloud)]
    candidates, notes = ask_candidates(probe_all(usable, cloud_on), requested, cloud_on)
    if not candidates:
        return _logged(_empty("cluster_down", notes), repo)
    label = f"ask-{new_run_id()}"
    names = tuple(c.name for c in candidates)
    try:
        result = read_only_call(cfg, names, repo, ASK_SYSTEM, ask_task(text), label, "ask", timeout_s, env,
                                state_root() / "ask" / f"{label}.log")
    except SlotTimeout as exc:
        return _logged(_empty("cluster_down", (*notes, str(exc))), repo)
    reply = result.reply
    ok = reply.ok and bool(reply.text.strip())
    report = {
        "status": "ok" if ok else "error",
        "answer": cap_words(reply.text, MAX_ANSWER_WORDS) if ok else None,
        "backend": result.backend,
        "model": result.model,
        "seconds": reply.seconds,
        **({"notes": list(notes)} if notes else {}),
        **({} if ok else {"error": reply.error or "пустой ответ"}),
    }
    return _logged(report, repo)
