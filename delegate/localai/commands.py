"""Command handlers: validate arguments, call the domain modules, return (JSON payload, exit code)."""
from __future__ import annotations

import argparse
import os
import shutil
import time
from dataclasses import asdict
from pathlib import Path

from . import gitops
from .ask import run_ask
from .auto import MAX_PARALLEL, resume_auto, run_auto
from .autopilot import autopilot
from .batch import Hooks as BatchHooks, Step, run_batch
from .backends import probe_all
from .base_check import check_base
from .bench import BENCH_TIMEOUT_S, bench_node, record_bench
from .claude_cli import find_claude
from .config import Backend, ClusterConfig, load_config, load_key
from .errors import DelegateError
from .integration import check_packages
from .goals import MAX_BUDGET, GoalStore
from .housekeeping import clean_done, clean_run, merge_run
from .outcome import OK_STATUSES
from .paths import goals_dir
from .pipeline import answer_run, start_run
from .plan import DirectTask
from .ps import occupancy, ps_report
from .report import build_auto_report, build_report
from .sandbox import sandbox_kind
from .scope_rules import build_scope
from .special_tokens import check_files, check_text
from .state import RUN_ID, RunRequest
from .stats import stats_report
from .turns import MAX_LOG_CHARS, turns_report
from .webui import serve
from .worker_test import run_worker_tests

EXIT_OK, EXIT_ACT, EXIT_INPUT = 0, 1, 2
MAX_TEXT_BYTES = 200_000
MAX_TEST_CHARS = 2000
MAX_ANSWER_CHARS = 10_000
MAX_TIMEOUT_S = 4 * 3600
BENCH_BUSY = "узел занят задачами delegate: замер исказит и их, и себя (--force — всё равно мерить)"

Result = tuple[dict, int]


def _config(args: argparse.Namespace) -> ClusterConfig:
    return load_config(Path(args.env_file))


def _read_text(path: str, flag: str) -> str:
    file = Path(path)
    try:
        if not file.is_file() or file.stat().st_size > MAX_TEXT_BYTES:
            raise DelegateError(f"{flag} {path}: нет файла или он больше {MAX_TEXT_BYTES} байт")
        text = file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DelegateError(f"{flag} {path}: не читается ({exc})") from exc
    if not text.strip():
        raise DelegateError(f"{flag} {path}: файл пуст")
    check_text(text, f"{flag} {path}")
    return text


def _test_cmd(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not raw.strip() or len(raw) > MAX_TEST_CHARS or raw.lstrip().startswith("-") or "\0" in raw:
        raise DelegateError("--test: пустая, слишком длинная или начинается с '-'")
    return raw


def _integration(raw: list[str] | tuple[str, ...] | None, test: str | None, scope: tuple[str, ...]) -> tuple[str, ...]:
    """--integration packages: same rules as the queue's field, found before any worktree exists."""
    packages = tuple(raw or ())
    if packages and test is None:
        raise DelegateError("integration требует test")
    check_packages(packages, scope)
    return packages


def _timeout(value: int) -> int:
    if not 1 <= value <= MAX_TIMEOUT_S:
        raise DelegateError(f"--timeout: от 1 до {MAX_TIMEOUT_S} секунд")
    return value


def _exit_for(status: str) -> int:
    return EXIT_OK if status in OK_STATUSES else EXIT_ACT


def _run_step(cfg: ClusterConfig, cwd: Path, args: argparse.Namespace) -> dict:
    """One `delegate run`: shared by cmd_run and the steps of `delegate batch` (cwd = the step's repository)."""
    repo = gitops.repo_root(cwd)
    spec = _read_text(args.spec, "--spec")
    base = _base(repo, args.base)
    scope = build_scope(repo, cwd, args.scope, args.read, gitops.repo_artifacts(repo), base=base)
    check_files(repo, scope.read, "--read")
    check_files(repo, scope.entries, "--scope")
    # check_files skips what is missing in the main tree; a base-only file the worker will read must be checked too.
    if base is not None:
        for rel in scope.read:
            if not (repo / rel).is_file():
                data = gitops.show_file(repo, base, rel)
                if data is not None:
                    check_text(data.decode("utf-8", errors="replace"), f"--read {rel}")
    integration = _integration(args.integration, args.test, scope.entries)
    request = RunRequest(
        str(repo), spec, scope.entries, scope.read, _test_cmd(args.test), args.size, args.worker, args.reviewer,
        args.fix_rounds, args.questions, args.arbiter, _timeout(args.timeout), args.scout, scope.artifacts,
        integration=integration,
    )
    return build_report(start_run(cfg, request, scope, dict(os.environ), base=base))


def cmd_run(args: argparse.Namespace) -> Result:
    report = _run_step(_config(args), Path.cwd(), args)
    return report, _exit_for(report["status"])


def _base(repo: Path, raw: str | None) -> str | None:
    """--base must name an existing commit before any worktree is made; '-…' would read as a git option."""
    if raw is None:
        return None
    if not raw.strip() or raw.startswith("-") or "\0" in raw:
        raise DelegateError("--base: пустая или начинается с '-'")
    try:
        gitops.rev_parse(repo, raw)
    except DelegateError as exc:
        raise DelegateError(f"--base {raw}: нет такой ветки или коммита") from exc
    return raw


def cmd_answer(args: argparse.Namespace) -> Result:
    text = args.text.strip()
    if not text or len(text) > MAX_ANSWER_CHARS:
        raise DelegateError(f"ответ пустой или длиннее {MAX_ANSWER_CHARS} символов")
    report = build_report(answer_run(_config(args), args.run_id, text, dict(os.environ)))
    return report, _exit_for(report["status"])


def cmd_ask(args: argparse.Namespace) -> Result:
    repo = gitops.repo_root(Path.cwd())
    report = run_ask(_config(args), repo, args.question, args.backend, _timeout(args.timeout), dict(os.environ))
    return report, EXIT_OK if report["status"] == "ok" else EXIT_ACT


def _direct(args: argparse.Namespace, repo: Path) -> DirectTask | None:
    """--scope makes the goal one ready task. Paths resolve from the current directory, as in `delegate
    run`, and are checked now rather than overnight; --read or --size alone would do nothing: refused."""
    if not args.scope:
        if args.read or args.size:
            raise DelegateError("--read и --size работают только с --scope: укажи, какие файлы задача может менять")
        return None
    scope = build_scope(repo, Path.cwd(), args.scope, args.read, gitops.repo_artifacts(repo))
    check_files(repo, scope.read, "--read")
    check_files(repo, scope.entries, "--scope")
    return DirectTask(scope.entries, scope.read, args.size or "small")


def cmd_auto(args: argparse.Namespace) -> Result:
    cfg, repo = _config(args), gitops.repo_root(Path.cwd())
    if not 1 <= args.max_parallel <= MAX_PARALLEL:
        raise DelegateError(f"--max-parallel: от 1 до {MAX_PARALLEL}")
    if not 1 <= args.budget <= MAX_BUDGET:
        raise DelegateError(f"--budget: от 1 до {MAX_BUDGET} вызовов Claude")
    goal = _read_text(args.goal, "--goal")
    state = run_auto(cfg, repo, goal, _test_cmd(args.test), args.max_parallel, _timeout(args.timeout), dict(os.environ),
                     budget=args.budget, direct=_direct(args, repo))
    report = build_auto_report(state)
    return report, _exit_for(report["status"])


def cmd_resume(args: argparse.Namespace) -> Result:
    if not args.auto_id.startswith("auto-") or not RUN_ID.fullmatch(args.auto_id):
        raise DelegateError("ожидался id автономного запуска вида auto-YYYYMMDD-HHMMSS-xxxxxx")
    if not 1 <= args.max_parallel <= MAX_PARALLEL:
        raise DelegateError(f"--max-parallel: от 1 до {MAX_PARALLEL}")
    state = resume_auto(_config(args), args.auto_id, args.max_parallel, _timeout(args.timeout), dict(os.environ))
    report = build_auto_report(state)
    return report, _exit_for(report["status"])


def cmd_status(args: argparse.Namespace) -> Result:
    cfg = _config(args)
    try:
        repo = gitops.repo_root(Path.cwd())
    except DelegateError:
        repo = None
    cloud_on = gitops.cloud_enabled(repo) if repo else False
    # The local gateway is always shown; NVIDIA itself is contacted only from a cloud-on repo.
    probes = probe_all(cfg.backends, cloud_allowed=True, upstream=cloud_on)
    slots = occupancy(cfg).summary(cfg.backends)
    backends = [
        {"name": p.name, "healthy": p.healthy, "allowed": cloud_on or not p.cloud, "model": p.model, "cloud": p.cloud,
         "detail": p.detail, "slots": slots[p.name],
         "busy": slots[p.name]["worker"]["busy"] >= slots[p.name]["worker"]["total"]}
        for p in probes.values()
    ]
    try:
        claude = find_claude(cfg.claude_bin)
    except DelegateError:
        claude = None
    usable = any(b["healthy"] and b["allowed"] for b in backends)
    tools = {"claude": claude, "git": shutil.which("git"), "sandbox": sandbox_kind()}
    report = {"status": "ok" if usable else "cluster_down", "repo": str(repo) if repo else None, "cloud": cloud_on,
              "backends": backends, "tools": tools}
    return report, EXIT_OK if usable else EXIT_ACT


def cmd_cloud(args: argparse.Namespace) -> Result:
    repo = gitops.repo_root(Path.cwd())
    if args.action in ("on", "off"):
        gitops.set_cloud(repo, args.action == "on")
    return {"status": "ok", "repo": str(repo), "cloud": gitops.cloud_enabled(repo)}, EXIT_OK


def cmd_merge(args: argparse.Namespace) -> Result:
    report = merge_run(args.run_id, args.squash)
    return report, EXIT_OK if report["status"] == "ok" else EXIT_ACT


def cmd_clean(args: argparse.Namespace) -> Result:
    if bool(args.run_id) == bool(args.done):
        raise DelegateError("укажи RUN_ID или --done")
    if args.done:
        return clean_done(gitops.repo_root(Path.cwd())), EXIT_OK
    return clean_run(args.run_id), EXIT_OK


def cmd_ps(args: argparse.Namespace) -> Result:
    return ps_report(_config(args)), EXIT_OK


def _top(value: int) -> int:
    if not 1 <= value <= 50:
        raise DelegateError("--top: от 1 до 50")
    return value


def cmd_worker_test(args: argparse.Namespace) -> Result:
    """Run by the worker's test wrapper (worker_test.py), not by people."""
    if not RUN_ID.fullmatch(args.run_id):
        raise DelegateError(f"недопустимый RUN_ID {args.run_id!r}")
    payload = run_worker_tests(_config(args), args.run_id)
    return payload, EXIT_OK if payload["passed"] else EXIT_ACT


def cmd_turns(args: argparse.Namespace) -> Result:
    top = _top(args.top)
    try:
        with open(args.log, encoding="utf-8", errors="replace") as log:
            text = log.read(MAX_LOG_CHARS)  # только начало: логи большие и с бинарным мусором
    except OSError as exc:
        raise DelegateError(f"--log {args.log}: не читается ({exc})") from exc
    return {"status": "ok", "log": args.log, **turns_report(text, top)}, EXIT_OK


def _bench_nodes(cfg: ClusterConfig, names: list[str] | None) -> list[Backend]:
    """Local nodes in config order; with --node only the named ones."""
    local = [b for b in cfg.backends if not b.cloud]
    known = [b.name for b in local]
    unknown = [name for name in names or () if name not in known]
    if unknown:
        raise DelegateError(f"--node {unknown[0]}: такого локального узла нет (есть: {', '.join(known)})")
    return [b for b in local if not names or b.name in names]


def _bench_or_skip(backend: Backend, slots: dict, args: argparse.Namespace) -> dict:
    if not args.force and any(slots[backend.name][role]["busy"] > 0 for role in ("worker", "review")):
        return {"node": backend.name, "model": backend.model, "skipped": BENCH_BUSY}
    return bench_node(backend, load_key(backend.key_file), args.gen, args.runs, BENCH_TIMEOUT_S)


def cmd_bench(args: argparse.Namespace) -> Result:
    if not 16 <= args.gen <= 2048:
        raise DelegateError("--gen: от 16 до 2048 токенов")
    if not 1 <= args.runs <= 5:
        raise DelegateError("--runs: от 1 до 5 запросов на узел")
    cfg = _config(args)
    nodes = _bench_nodes(cfg, args.node)
    slots = occupancy(cfg).summary(cfg.backends)
    results = [_bench_or_skip(backend, slots, args) for backend in nodes]
    measured = any("gen_tps" in result for result in results)
    report = {"status": "ok" if measured else "error", "gen": args.gen, "runs": args.runs, "nodes": results}
    if measured:
        try:
            record_bench(report, time.time())
        except OSError as exc:  # a history that will not write must not lose the measurement itself
            report = {**report, "history_error": str(exc)}
    return report, EXIT_OK if measured else EXIT_ACT


def cmd_stats(args: argparse.Namespace) -> Result:
    if args.since < 1:
        raise DelegateError("--since: не меньше 1 дня")
    repo = str(gitops.repo_root(Path(args.repo))) if args.repo else None
    return stats_report(args.since, repo), EXIT_OK


def cmd_ui(args: argparse.Namespace) -> Result:
    if not 1 <= args.port <= 65535:
        raise DelegateError("--port: от 1 до 65535")
    return serve(_config(args), args.port, open_browser=not args.no_open), EXIT_OK


def cmd_queue_add(args: argparse.Namespace) -> Result:
    repo = gitops.repo_root(Path.cwd())
    goal = GoalStore(goals_dir()).add(repo, _read_text(args.goal, "--goal"), _test_cmd(args.test), args.budget,
                                      direct=_direct(args, repo))
    return {"status": "ok", "goal": asdict(goal)}, EXIT_OK


def cmd_queue_ls(args: argparse.Namespace) -> Result:
    return {"status": "ok", "goals": [asdict(goal) for goal in GoalStore(goals_dir()).list()]}, EXIT_OK


def cmd_queue_rm(args: argparse.Namespace) -> Result:
    return {"status": "ok", "goal": asdict(GoalStore(goals_dir()).cancel(args.goal_id))}, EXIT_OK


def cmd_autopilot(args: argparse.Namespace) -> Result:
    goals = autopilot(_config(args), GoalStore(goals_dir()), dict(os.environ), once=args.once)
    return {"status": "ok", "goals": [asdict(goal) for goal in goals]}, EXIT_OK


def _batch_step(cfg: ClusterConfig, step: Step, base: str | None, repo: Path) -> dict:
    args = argparse.Namespace(**{**asdict(step), "scope": list(step.scope), "read": list(step.read), "base": base})
    return _run_step(cfg, repo, args)


def _preflight(steps: tuple[Step, ...]) -> None:
    """What `run` would refuse anyway, found before the first step starts rather than hours into the queue."""
    for step in steps:
        try:
            _read_text(step.spec, "spec")
            _test_cmd(step.test)
            _timeout(step.timeout)
        except DelegateError as exc:
            raise DelegateError(f"шаг {step.id}: {exc}") from exc


def cmd_batch(args: argparse.Namespace) -> Result:
    cfg, queue_file = _config(args), Path(args.queue)
    hooks = BatchHooks(run_step=lambda step, base, repo: _batch_step(cfg, step, base, repo),
                       base_check=lambda step, base, repo: check_base(step, base, repo, cfg.backends))
    report = run_batch(queue_file, hooks, dict(os.environ), default_repo=lambda: gitops.repo_root(Path.cwd()),
                       preflight=_preflight)
    return report, EXIT_OK if report["status"] == "ok" else EXIT_ACT
