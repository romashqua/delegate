"""Progress file of `delegate batch`: one row per step in `<queue>.state.json`, written atomically after every step."""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .errors import DelegateError


@dataclass(frozen=True)
class StepState:
    id: str
    status: str = "pending"  # pending | running | ok | failed | skipped
    run_id: str | None = None
    branch: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    seconds: float | None = None
    report_status: str | None = None
    error: str | None = None


def load_done(state_file: Path, ids: set[str]) -> dict[str, StepState]:
    """Steps finished ok in an earlier run of this queue. A damaged file stops the batch: guessing would redo or skip work."""
    if not state_file.exists():
        return {}
    try:
        rows = json.loads(state_file.read_text(encoding="utf-8"))["steps"]
        known = {f.name for f in fields(StepState)}
        loaded = [StepState(**{k: v for k, v in row.items() if k in known}) for row in rows]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DelegateError(f"{state_file}: state-файл не читается ({exc}); удали его, чтобы начать очередь заново") from exc
    return {s.id: s for s in loaded if s.id in ids and s.status == "ok" and s.branch}


def save_state(state_file: Path, states: tuple[StepState, ...]) -> None:
    tmp = state_file.with_name(state_file.name + ".tmp")
    tmp.write_text(json.dumps({"steps": [asdict(s) for s in states]}, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, state_file)


def stamp(moment: float, pattern: str) -> str:
    return time.strftime(pattern, time.localtime(moment))
