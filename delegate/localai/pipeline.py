"""`delegate run` and `delegate answer`: worktree, scout brief, a worker slot on the first idle
backend of the pool (queued while all are busy), worker rounds, then the arbiter."""
from __future__ import annotations

import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable, Mapping

from . import gitops
from .backends import Probe, probe_all
from .config import ClusterConfig
from .driver import conclude, drive, fail, finish
from .errors import DelegateError
from .paths import BRIEF_FILE, worktrees_dir
from .prompts import scout_task, worker_answer, worker_task
from .questions import record_answer
from .scope_rules import Scope
from .scout import scout_brief, scout_enabled
from .selection import CLOUD_REFUSED, choose_reviewer, worker_candidates
from .slots import SlotTimeout, Ticket, capacity, hold_slot
from .stages import call_worker, start_session
from .state import RunRequest, RunState, load_state, new_run_id, run_dir, run_lock, save_state
from .workspace import assign_roles, create_run, open_context, stub_state


def guarded(run_id: str, work: Callable[[], RunState]) -> RunState:
    """DelegateError ends the run as error; anything else (Ctrl-C, SIGTERM, a bug) is recorded as error
    and re-raised, so no state is ever left 'running' by a dead process."""
    try:
        return work()
    except DelegateError as exc:
        failed = fail(run_id, str(exc))
        if failed is None:
            raise
        return failed
    except BaseException as exc:
        fail(run_id, f"прервано: {type(exc).__name__}: {exc}")
        raise


def _scout(cfg: ClusterConfig, state: RunState, probes: Mapping[str, Probe], env: Mapping[str, str]) -> tuple[RunState, str]:
    request = state.request
    if not scout_enabled(request):
        return state, request.brief  # the worker prompt fences it as unverified context; never in the spec
    folder = run_dir(state.run_id)
    task = scout_task(request.spec, request.scope, request.read)
    view, brief = scout_brief(cfg, probes, Path(state.worktree), task, state.run_id, request.timeout_s, env,
                              folder / "logs", folder / BRIEF_FILE)
    note = () if view.ok else (f"разведка не удалась: {view.error}",)
    scouted = replace(state, scout=view, notes=(*state.notes, *note))
    save_state(scouted)
    return scouted, brief


def _busy_note(names: tuple[str, ...], chosen: str) -> tuple[str, ...]:
    skipped = names[: names.index(chosen)]
    return (f"{', '.join(skipped)} заняты — код пишет {chosen}",) if skipped else ()


def _work(cfg: ClusterConfig, state: RunState, probes: Mapping[str, Probe], cloud_on: bool,
          candidates: tuple[Probe, ...], env: Mapping[str, str]) -> RunState:
    request = state.request
    state, brief = _scout(cfg, state, probes, env)
    names = tuple(c.name for c in candidates)
    ticket = Ticket(state.run_id, request.repo, "worker", names, os.getpid(), time.time(), "worker")
    try:
        with hold_slot(capacity(cfg.backends, "worker"), names, "worker", ticket) as name:
            reviewer, review_notes = choose_reviewer(probes, request.reviewer, probes[name], cloud_on)
            state = assign_roles(state, probes[name], reviewer, _busy_note(names, name) + review_notes)
            state = start_session(state)
            ctx = open_context(cfg, state, env)
            reply = call_worker(ctx, state, worker_task(state.run_id, request.spec, brief), "worker-0", new_session=True)
            state, status, error = drive(ctx, state, reply)
    except SlotTimeout as exc:
        return finish(replace(state, notes=(*state.notes, str(exc))), "cluster_down")
    return conclude(ctx, state, status, error)


def create_safely(run_id: str, request: RunRequest, scope: Scope, notes: tuple[str, ...], base: str | None,
            copy_read: bool) -> RunState:
    """A failure half-way (worktree made, state not saved yet) is rolled back instead of leaking."""
    try:
        return create_run(run_id, request, scope, notes, base, copy_read)
    except BaseException:
        gitops.worktree_remove(Path(request.repo), worktrees_dir() / run_id)
        gitops.branch_delete(Path(request.repo), f"local-ai/{run_id}")
        raise


def start_run(cfg: ClusterConfig, request: RunRequest, scope: Scope, env: Mapping[str, str],
              base: str | None = None, copy_read: bool = True) -> RunState:
    cloud_on = gitops.cloud_enabled(Path(request.repo))
    probes = probe_all(cfg.backends, cloud_on)
    candidates, notes = worker_candidates(probes, request.worker, request.size, cloud_on)  # may refuse cloud
    run_id = new_run_id()
    with run_lock(run_id):
        if not candidates:
            stub = stub_state(run_id, request, notes, "cluster_down")
            save_state(stub)
            return stub
        state = create_safely(run_id, request, scope, notes, base, copy_read)
        return guarded(run_id, lambda: _work(cfg, state, probes, cloud_on, candidates, env))


def _pending(cfg: ClusterConfig, run_id: str) -> RunState:
    state = load_state(run_id)
    if state.phase != "question" or not state.questions or state.questions[-1].a is not None or state.worker is None:
        raise DelegateError(f"запуск {run_id} не ждёт ответа (фаза {state.phase}, статус {state.status})")
    backend = cfg.get(state.worker.backend)
    if backend is not None and backend.cloud and not gitops.cloud_enabled(Path(state.request.repo)):
        raise DelegateError(CLOUD_REFUSED.format(name=backend.name))
    return state


def _resume(cfg: ClusterConfig, state: RunState, answer: str, env: Mapping[str, str]) -> RunState:
    answered = record_answer(state, answer)
    save_state(answered)
    ctx = open_context(cfg, answered, env)
    reply = call_worker(ctx, answered, worker_answer(answer), f"worker-a{len(answered.questions)}")
    return conclude(ctx, *drive(ctx, answered, reply))


def answer_run(cfg: ClusterConfig, run_id: str, answer: str, env: Mapping[str, str]) -> RunState:
    """The session stays with its worker backend, so `answer` queues for that backend's slot."""
    with run_lock(run_id):
        state = _pending(cfg, run_id)
        backend = state.worker.backend
        ticket = Ticket(run_id, state.request.repo, "worker", (backend,), os.getpid(), time.time(), "worker")
        try:
            with hold_slot(capacity(cfg.backends, "worker"), (backend,), "worker", ticket):
                return guarded(run_id, lambda: _resume(cfg, state, answer, env))
        except SlotTimeout as exc:
            raise DelegateError(f"исполнитель {backend} занят: {exc}; повтори delegate answer позже") from exc
