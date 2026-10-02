"""`delegate ps`: what the cluster is doing right now, across every delegate process.

Sources: slot locks (who works where), queue tickets (who waits), run states (who waits for an
answer) and run locks (a 'running' state whose lock is free belongs to a dead process: stalled).
"""
from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass

from .config import Backend, ClusterConfig
from .slots import SlotRow, capacity, holders, waiting
from .state import RunState, iter_states, run_is_live


@dataclass(frozen=True)
class Occupancy:
    rows: tuple[SlotRow, ...]

    def summary(self, backends: tuple[Backend, ...]) -> dict[str, dict]:
        busy = Counter((r.backend, r.role) for r in self.rows if r.holder is not None)
        total = Counter((r.backend, r.role) for r in self.rows)
        return {
            b.name: {role: {"busy": busy[(b.name, role)], "total": total[(b.name, role)]} for role in ("worker", "review")}
            for b in backends
        }


def occupancy(cfg: ClusterConfig) -> Occupancy:
    return Occupancy(holders(capacity(cfg.backends, "worker"), capacity(cfg.backends, "review")))


def _elapsed(since: float, now: float) -> float:
    return round(max(0.0, now - since), 1) if since else 0.0


def _slot_rows(rows: tuple[SlotRow, ...], states: dict[str, RunState], now: float) -> list[dict]:
    found = []
    for row in rows:
        holder = row.holder
        if holder is None:
            continue
        state = states.get(holder.run_id)
        found.append({
            "run_id": holder.run_id, "repo": holder.repo, "backend": row.backend, "slot": f"{row.role}#{row.index}",
            "state": holder.purpose or row.role, "phase": state.phase if state else None,
            "elapsed_s": _elapsed(state.started_at if state else holder.since, now),
        })
    return found


def _state_rows(states: dict[str, RunState], busy_ids: set[str], now: float) -> list[dict]:
    found = []
    for state in states.values():
        if state.phase == "question":
            kind = "waiting_answer"
        elif state.phase == "running" and state.run_id not in busy_ids:
            kind = "running" if run_is_live(state.run_id) else "stalled"
        else:
            continue
        found.append({
            "run_id": state.run_id, "repo": state.request.repo,
            "backend": state.worker.backend if state.worker else None, "state": kind, "phase": state.phase,
            "question": state.questions[-1].q if kind == "waiting_answer" and state.questions else None,
            "elapsed_s": _elapsed(state.started_at, now),
        })
    return found


def ps_report(cfg: ClusterConfig) -> dict:
    now = time.time()
    occ = occupancy(cfg)
    states = {s.run_id: s for s in iter_states()[0]}
    slot_rows = _slot_rows(occ.rows, states, now)
    queued = [
        {"run_id": t.run_id, "repo": t.repo, "backend": None, "candidates": list(t.backends), "state": "queued",
         "purpose": t.purpose or t.role, "elapsed_s": _elapsed(t.since, now)}
        for t in waiting()
    ]
    busy_ids = {r["run_id"] for r in slot_rows} | {q["run_id"] for q in queued}
    return {
        "status": "ok",
        "runs": slot_rows + queued + _state_rows(states, busy_ids, now),
        "slots": occ.summary(cfg.backends),
    }
