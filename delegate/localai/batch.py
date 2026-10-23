"""`delegate batch <queue.json>`: steps cut by the architect run one after another on the cluster, each exactly like
`delegate run`, with no Claude calls. A step may start from the branch an earlier step of the same queue made
(`base` = that step's id). A failed step skips everything that builds on it; independent steps go on.
`"base": "@ok:<branch>"` starts the step from the branch of the last `ok` step above it in the queue (from <branch>
when none is ok yet), so green steps pile up in one line and a failure does not cut it; `"needs": ["W10", ...]`
lists earlier steps that must all be `ok`, else the step is `skipped`. Progress
lives in `<name>.state.json` next to the queue file, so a rerun skips the finished steps and redoes the rest.
Nothing is merged into the user's branch here — that stays `delegate merge`.

Queue file: {"repo": path|null, "defaults": {...}, "steps": [step, ...]}. A step: id, spec, scope, and optionally
read, test, base, size, worker, reviewer, fix_rounds, questions, arbiter, scout, timeout (all but id, spec, scope,
read, test, base, needs may sit in "defaults"), `base_red_ok` and `integration`: a list of Go packages (`./svc/x` or
`./svc/x/...`, each covering a path of `scope`) whose integration tests delegate runs on Docker, outside the
sandbox, after a green `test` (needs `test`; never in "defaults"). Before a step with `test` starts, its `test` runs on the
base (HEAD, the `base` branch or the branch of an earlier step) in a throwaway worktree, within the step's
`timeout`: a red base fails the step without an executor. `"base_red_ok": true` turns that off, for a step whose
base is red by design (an earlier step wrote the acceptance tests). A scope path inside a git submodule is
refused when the queue is loaded: put the submodule's path into `repo`."""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from . import gitops
from . import notify as notify_mod
from .batch_state import StepState, load_done, save_state, stamp
from .errors import DelegateError, Interrupted
from .integration import check_packages
from .outcome import OK_STATUSES
from .procs import append_private
from .review import FORMAT_ISSUE

WORKERS = ("auto", "gpu", "mac", "lenovo", "nvidia")
CHOICES = {"size": ("big", "small"), "worker": WORKERS, "reviewer": (*WORKERS, "none"),
           "questions": ("session", "claude"), "arbiter": ("session", "claude"), "scout": ("auto", "on", "off")}
FIX_ROUNDS = range(4)
# the defaults of `delegate run`, except questions/arbiter: a queue runs unattended, so Claude answers (s252)
BUILTIN = {"size": "small", "worker": "auto", "reviewer": "auto", "fix_rounds": 1, "questions": "claude",
           "arbiter": "claude", "scout": "auto", "timeout": 3600}
STEP_KEYS = frozenset({"id", "spec", "scope", "read", "test", "base", "needs", "base_red_ok", "integration", *BUILTIN})
OK_BASE = "@ok:"  # base = the branch of the last ok step above; the rest is the fallback branch
STEP_ID = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
MAX_QUEUE_BYTES = 1_000_000
MAX_ERROR_CHARS = 300
FORMAT_NOTE = "вердикт не по формату, test зелёный"  # a step that passed without a usable review


@dataclass(frozen=True)
class Step:
    id: str
    spec: str  # absolute
    scope: tuple[str, ...]
    read: tuple[str, ...]
    test: str | None
    size: str
    worker: str
    reviewer: str
    fix_rounds: int
    questions: str
    arbiter: str
    scout: str
    timeout: int
    base: str | None  # id of an earlier step, `@ok:<branch>`, or a branch/commit as in `run --base`; None = HEAD
    base_red_ok: bool = False  # the base is red by design: skip the test-on-base check
    integration: tuple[str, ...] = ()  # Go packages for the Docker integration run after a green test
    needs: tuple[str, ...] = ()  # ids of earlier steps that must all be ok, else this step is skipped


@dataclass(frozen=True)
class Queue:
    repo: Path
    steps: tuple[Step, ...]


@dataclass(frozen=True)
class Hooks:
    """The outside world, replaceable in tests. run_step(step, base_ref, repo) returns a `delegate run` report."""
    run_step: Callable[[Step, str | None, Path], dict]
    # base_check(step, base_ref, repo) -> None, or why the step must not start (its test is red on the base)
    base_check: Callable[[Step, str | None, Path], str | None] = lambda step, base, repo: None
    notify: Callable[[str, str, Mapping[str, str]], Any] = notify_mod.notify
    clock: Callable[[], float] = time.time


def _str_list(label: str, value: Any, *, required: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value) or (required and not value):
        raise DelegateError(f"{label}: ожидался {'непустой ' if required else ''}список непустых строк")
    return tuple(value)


def _choice(label: str, value: Any) -> str:
    if value not in CHOICES[label]:
        raise DelegateError(f"{label}: {value!r}, допустимо {', '.join(CHOICES[label])}")
    return value


def _build_step(raw: Any, defaults: dict, repo: Path, position: int) -> Step:
    if not isinstance(raw, dict):
        raise DelegateError(f"steps[{position}]: ожидался объект")
    unknown = sorted(set(raw) - STEP_KEYS)
    if unknown:
        raise DelegateError(f"steps[{position}]: неизвестное поле {unknown[0]}")
    merged = {**BUILTIN, **defaults, **raw}
    sid = merged.get("id")
    if not isinstance(sid, str) or not STEP_ID.fullmatch(sid):
        raise DelegateError(f"steps[{position}] id: ожидалось [A-Za-z0-9_.-], 1-40 символов")
    label = f"шаг {sid}"
    spec = merged.get("spec")
    if not isinstance(spec, str) or not spec.strip():
        raise DelegateError(f"{label} spec: обязательный путь к файлу")
    rounds, timeout = merged["fix_rounds"], merged["timeout"]
    if isinstance(rounds, bool) or rounds not in FIX_ROUNDS:
        raise DelegateError(f"{label} fix_rounds: от 0 до {FIX_ROUNDS[-1]}")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
        raise DelegateError(f"{label} timeout: целое число секунд")
    base = merged.get("base")
    if isinstance(base, str) and base.startswith(OK_BASE) and not base[len(OK_BASE):].strip():
        raise DelegateError(f"{label} base: после {OK_BASE} нужна запасная ветка")
    for key in ("test", "base"):
        if merged.get(key) is not None and (not isinstance(merged[key], str) or not merged[key].strip()):
            raise DelegateError(f"{label} {key}: строка или null")
    red_ok = merged.get("base_red_ok", False)
    if not isinstance(red_ok, bool):
        raise DelegateError(f"{label} base_red_ok: true или false")
    try:
        choices = {name: _choice(name, merged[name]) for name in CHOICES}
        scope = _str_list("scope", merged.get("scope"), required=True)
        read = _str_list("read", merged.get("read", []), required=False)
        integration = _str_list("integration", merged.get("integration", []), required=False)
        needs = _str_list("needs", merged.get("needs", []), required=False)
        if integration and merged.get("test") is None:
            raise DelegateError("integration требует test")
        check_packages(integration, scope)
    except DelegateError as exc:
        raise DelegateError(f"{label} {exc}") from exc
    return Step(sid, str(repo / spec), scope, read, merged.get("test"), fix_rounds=rounds, timeout=timeout,
                base=merged.get("base"), base_red_ok=red_ok, integration=integration, needs=needs, **choices)


def _check_bases(steps: tuple[Step, ...]) -> None:
    seen: set[str] = set()
    ids = {s.id for s in steps}
    for step in steps:
        if step.id in seen:
            raise DelegateError(f"шаг {step.id}: id повторяется")
        if step.base in ids and step.base not in seen:
            raise DelegateError(f"шаг {step.id} base: {step.base} должен стоять в очереди выше")
        for need in step.needs:
            if need not in seen:
                where = "должен стоять в очереди выше" if need in ids else "нет в очереди"
                raise DelegateError(f"шаг {step.id} needs: {need} {where}")
        seen.add(step.id)


def _check_submodules(repo: Path, steps: tuple[Step, ...]) -> None:
    """scope.py refuses a change inside a submodule only after the worker has run; say so before the queue starts."""
    modules = gitops.submodule_paths(repo)
    for step in steps:
        for raw in step.scope:
            real = Path(os.path.realpath(repo / raw))  # as scope_rules does: symlinks and `..` resolved, absolute kept
            if not real.is_relative_to(repo):
                continue
            rel = real.relative_to(repo).as_posix()
            module = next((m for m in modules if rel == m or rel.startswith(f"{m}/")), None)
            if module:
                raise DelegateError(f"шаг {step.id}: scope {raw} в подмодуле {module}: укажи repo={repo / module}")


def _repo_of(data: dict, default_repo: Callable[[], Path]) -> Path:
    raw = data.get("repo")
    if raw is not None and (not isinstance(raw, str) or not raw.strip()):
        raise DelegateError("repo: путь к репозиторию или null")
    repo = Path(raw).expanduser() if raw else default_repo()
    if not repo.is_dir():
        raise DelegateError(f"repo {repo}: нет такого каталога")
    return repo.resolve()


def load_queue(path: Path, default_repo: Callable[[], Path]) -> Queue:
    try:
        if path.stat().st_size > MAX_QUEUE_BYTES:
            raise DelegateError(f"{path}: файл очереди больше {MAX_QUEUE_BYTES} байт")
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise DelegateError(f"{path}: не читается ({exc})") from exc
    except ValueError as exc:
        raise DelegateError(f"{path}: не JSON ({exc})") from exc
    if not isinstance(data, dict) or set(data) - {"repo", "defaults", "steps"}:
        raise DelegateError("очередь: объект с полями repo, defaults, steps")
    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict) or set(defaults) - set(BUILTIN):
        raise DelegateError(f"defaults: объект с полями из {', '.join(BUILTIN)}")
    if not isinstance(data.get("steps"), list) or not data["steps"]:
        raise DelegateError("steps: нужен непустой список шагов")
    repo = _repo_of(data, default_repo)
    steps = tuple(_build_step(raw, defaults, repo, n) for n, raw in enumerate(data["steps"]))
    _check_bases(steps)
    _check_submodules(repo, steps)
    return Queue(repo, steps)


@contextmanager
def _locked(queue_file: Path) -> Iterator[None]:
    try:
        handle = open(queue_file, encoding="utf-8")
    except OSError as exc:
        raise DelegateError(f"{queue_file}: не читается ({exc})") from exc
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DelegateError("эта очередь уже выполняется другим процессом delegate batch") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _sibling(queue_file: Path, suffix: str) -> Path:
    return queue_file.with_name(queue_file.stem + suffix)


def _tests_green(report: dict) -> bool:
    """The last round that committed (or rechecked) the branch tip ran the step's test and it passed."""
    tested = next((r for r in reversed(report.get("rounds") or []) if r.get("commit") or r.get("rechecked")), None)
    return tested is not None and tested.get("tests_passed") is True


def _only_verdict_format_failed(step: Step, report: dict) -> bool:
    """The reviewer answered twice, not as a JSON verdict, and the step's test is green: the work is usable.
    A reviewer that did not answer at all (network, slot timeout) is still `failed`."""
    review = report.get("review") or {}
    return (report.get("status") == "unreviewed" and review.get("issues") == [FORMAT_ISSUE]
            and step.test is not None and _tests_green(report))


def _from_report(step: Step, current: StepState, report: dict) -> StepState:
    status, branch = report.get("status"), report.get("branch")
    ok = status in OK_STATUSES or _only_verdict_format_failed(step, report)
    error = FORMAT_NOTE if ok and status not in OK_STATUSES else report.get("error")
    if ok and not branch:
        ok, error = False, "в отчёте нет ветки: зависимым шагам не от чего стартовать"
    return replace(current, status="ok" if ok else "failed", run_id=report.get("run_id"), branch=branch,
                   report_status=status, error=error)


def _execute(queue: Queue, step: Step, base: str | None, current: StepState, hooks: Hooks) -> StepState:
    """A DelegateError or any other error fails this step only; Ctrl-C/SIGTERM unwind, the step stays 'running'."""
    try:
        red = hooks.base_check(step, base, queue.repo)
        if red:
            return replace(current, status="failed", error=red[:MAX_ERROR_CHARS])
        return _from_report(step, current, hooks.run_step(step, base, queue.repo))
    except (Interrupted, KeyboardInterrupt):
        raise
    except Exception as exc:
        text = str(exc) if isinstance(exc, DelegateError) else f"{type(exc).__name__}: {exc}"
        return replace(current, status="failed", error=text[:MAX_ERROR_CHARS])


def _put(states: tuple[StepState, ...], index: int, new: StepState) -> tuple[StepState, ...]:
    return states[:index] + (new,) + states[index + 1:]


def _blocker(step: Step, states: tuple[StepState, ...]) -> str | None:
    """Why the step must not start: the step it builds on, or one of its `needs`, did not end ok."""
    by_id = {s.id: s for s in states}
    owner = by_id.get(step.base) if step.base else None  # base names an earlier step of this queue
    if owner is not None and owner.status != "ok":
        return f"база {owner.id} не готова"
    bad = next((by_id[n] for n in step.needs if by_id[n].status != "ok"), None)
    return None if bad is None else f"needs {bad.id} не готов ({bad.status})"


def _base_ref(step: Step, states: tuple[StepState, ...], index: int) -> str | None:
    """The `--base` of the step's run. `@ok:<fallback>` = the branch of the last ok step above it, else the fallback."""
    if step.base is not None and step.base.startswith(OK_BASE):
        return _last_ok_branch(states[:index]) or step.base[len(OK_BASE):].strip()
    owner = next((s for s in states if s.id == step.base), None)
    return owner.branch if owner else step.base


def _last_ok_branch(states: tuple[StepState, ...]) -> str | None:
    return next((s.branch for s in reversed(states) if s.status == "ok" and s.branch), None)


def _run_one(queue: Queue, index: int, states: tuple[StepState, ...], hooks: Hooks, files: tuple[Path, Path]
             ) -> tuple[StepState, ...]:
    step, (state_file, log_file) = queue.steps[index], files
    blocker = _blocker(step, states)
    if blocker is not None:
        append_private(log_file, f"== {step.id} skipped {blocker}")
        skipped = StepState(step.id, "skipped", error=blocker)
        save_state(state_file, _put(states, index, skipped))
        return _put(states, index, skipped)
    started = hooks.clock()
    running = StepState(step.id, "running", started_at=stamp(started, "%Y-%m-%dT%H:%M:%S"))
    base = _base_ref(step, states, index)
    states = _put(states, index, running)
    save_state(state_file, states)
    append_private(log_file, f"== {step.id} start {stamp(started, '%H:%M:%S')}")
    done = _execute(queue, step, base, running, hooks)
    ended = hooks.clock()
    done = replace(done, ended_at=stamp(ended, "%Y-%m-%dT%H:%M:%S"), seconds=round(ended - started, 1))
    append_private(log_file, f"== {step.id} end {stamp(ended, '%H:%M:%S')} status={done.status} "
                             f"sec={int(done.seconds or 0)} branch={done.branch}")
    states = _put(states, index, done)
    save_state(state_file, states)
    return states


def _summary(states: tuple[StepState, ...]) -> dict:
    count = {name: sum(1 for s in states if s.status == name) for name in ("ok", "failed", "skipped")}
    return {"status": "ok" if count["ok"] == len(states) else "failed", "steps": [asdict(s) for s in states],
            "last_ok_branch": _last_ok_branch(states), **count}


def run_batch(queue_file: Path, hooks: Hooks, env: Mapping[str, str], default_repo: Callable[[], Path],
              preflight: Callable[[tuple[Step, ...]], None] = lambda steps: None) -> dict:
    with _locked(queue_file):
        queue = load_queue(queue_file, default_repo)
        preflight(queue.steps)
        files = (_sibling(queue_file, ".state.json"), _sibling(queue_file, ".log"))
        done = load_done(files[0], {s.id for s in queue.steps})
        states = tuple(done.get(s.id) or StepState(s.id) for s in queue.steps)
        for index in range(len(queue.steps)):
            if states[index].status != "ok":
                states = _run_one(queue, index, states, hooks, files)
    report = _summary(states)
    body = "\n".join(f"{s.id}: {s.status}" for s in states)
    hooks.notify(f"delegate batch: ok {report['ok']}/{len(states)}", body, env)
    return report
