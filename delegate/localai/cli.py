"""CLI: every outcome, including failures, is one JSON object on stdout (never a traceback).

Exit codes: 0 ok/unverified, 1 the architect must act (any other status), 2 input/config errors.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import traceback

from . import batch, commands, procs, webui
from .budget import DEFAULT_BUDGET
from .config import DEFAULT_ENV_FILE
from .errors import DelegateError, Interrupted
from .paths import state_root
from .procs import append_private

WORKERS = batch.WORKERS
KEEP_AWAKE = frozenset({"run", "answer", "auto", "resume", "autopilot", "batch"})
CAFFEINATE = "/usr/bin/caffeinate"
DEFAULT_TIMEOUT_S = 3600  # a local model can think 10-20 min before its first edit
EXIT_INTERRUPTED = 130


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # argparse would print usage and exit 2 without JSON
        raise DelegateError(f"аргументы: {message}")


def _add_run(sub: argparse._SubParsersAction) -> None:
    run = sub.add_parser("run", help="выполнить задачу в отдельном worktree")
    run.add_argument("--spec", required=True, help="файл спецификации")
    run.add_argument("--scope", nargs="+", required=True, help="файлы и каталоги, которые можно менять")
    run.add_argument("--read", nargs="*", default=[], help="файлы-контекст (только чтение)")
    run.add_argument("--test", help="команда приёмочных тестов (выполняется в песочнице)")
    run.add_argument("--integration", action="append", metavar="PKG",
                     help="Go-пакет (./svc/x или ./svc/x/...) в scope: после зелёного --test delegate гоняет его "
                          "integration-тесты на Docker вне песочницы; повторяемый, нужен --test")
    run.add_argument("--size", choices=("big", "small"), default="small")
    run.add_argument("--worker", choices=WORKERS, default="auto")
    run.add_argument("--reviewer", choices=(*WORKERS, "none"), default="auto")
    run.add_argument("--fix-rounds", type=int, choices=range(4), default=1)
    run.add_argument("--questions", choices=("session", "claude"), default="session")
    run.add_argument("--arbiter", choices=("session", "claude"), default="session")
    run.add_argument("--scout", choices=("auto", "on", "off"), default="auto", help="auto: только для --size big")
    run.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S, help="секунд на один шаг")
    run.add_argument("--base", help="ветка или коммит, от которых стартует запуск (шаг поверх ветки прошлого шага); "
                                    "--read из неё не перезаписываются; по умолчанию HEAD")
    run.set_defaults(handler=commands.cmd_run)


def _direct_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--scope", nargs="+", default=[],
                        help="цель — готовая задача: файлы, которые можно менять (без разведки и плана)")
    parser.add_argument("--read", nargs="*", default=[], help="файлы-контекст прямой задачи (только с --scope)")
    parser.add_argument("--size", choices=("big", "small"), help="размер прямой задачи (по умолчанию small)")


def _add_bench(sub: argparse._SubParsersAction) -> None:
    bench = sub.add_parser("bench", help="замер скорости локальных узлов одним и тем же запросом с кодом")
    bench.add_argument("--node", action="append", help="мерить только этот узел (можно повторять)")
    bench.add_argument("--gen", type=int, default=256, help="токенов генерации в запросе (16-2048)")
    bench.add_argument("--runs", type=int, default=2, help="запросов на узел, в отчёте медиана (1-5)")
    bench.add_argument("--force", action="store_true", help="мерить и узел, занятый задачами delegate")
    bench.set_defaults(handler=commands.cmd_bench)


def _add_others(sub: argparse._SubParsersAction) -> None:
    sub.add_parser("status", help="бэкенды, слоты, облако, инструменты").set_defaults(handler=commands.cmd_status)
    sub.add_parser("ps", help="активные и ждущие запуски кластера").set_defaults(handler=commands.cmd_ps)
    cloud = sub.add_parser("cloud", help="облако в текущем репозитории")
    cloud.add_argument("action", choices=("on", "off", "status"))
    cloud.set_defaults(handler=commands.cmd_cloud)
    ask = sub.add_parser("ask", help="вопрос по кодовой базе (только чтение)")
    ask.add_argument("question")
    ask.add_argument("--backend", choices=WORKERS, default="auto")
    ask.add_argument("--timeout", type=int, default=600)
    ask.set_defaults(handler=commands.cmd_ask)
    answer = sub.add_parser("answer", help="ответить исполнителю")
    answer.add_argument("run_id")
    answer.add_argument("text")
    answer.set_defaults(handler=commands.cmd_answer)
    auto = sub.add_parser("auto", help="автономно: план, задачи, слияние, ревью")
    auto.add_argument("--goal", required=True)
    auto.add_argument("--test")
    auto.add_argument("--max-parallel", type=int, default=4)
    auto.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)
    auto.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help="вызовов Claude на цель (1-100)")
    _direct_args(auto)
    auto.set_defaults(handler=commands.cmd_auto)
    resume = sub.add_parser("resume", help="продолжить прерванный автономный запуск")
    resume.add_argument("auto_id")
    resume.add_argument("--max-parallel", type=int, default=4)
    resume.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S)
    resume.set_defaults(handler=commands.cmd_resume)
    queue = sub.add_parser("queue", help="очередь целей автопилота").add_subparsers(dest="queue_cmd", required=True)
    add = queue.add_parser("add", help="поставить цель (репозиторий — текущий)")
    add.add_argument("--goal", required=True, help="файл с формулировкой цели")
    add.add_argument("--test")
    add.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help="вызовов Claude на цель (1-100)")
    _direct_args(add)
    add.set_defaults(handler=commands.cmd_queue_add)
    queue.add_parser("ls", help="все цели").set_defaults(handler=commands.cmd_queue_ls)
    rm = queue.add_parser("rm", help="снять цель из очереди")
    rm.add_argument("goal_id")
    rm.set_defaults(handler=commands.cmd_queue_rm)
    queue_run = sub.add_parser("batch", help="очередь шагов из JSON-файла: узел проходит их по одному, как run, без Claude")
    queue_run.add_argument("queue", help="файл очереди; рядом пишутся <имя>.state.json и <имя>.log, повторный запуск "
                                         "пропускает готовые шаги")
    queue_run.set_defaults(handler=commands.cmd_batch)
    pilot = sub.add_parser("autopilot", help="выполнять цели из очереди без человека")
    pilot.add_argument("--once", action="store_true", help="разобрать очередь и выйти")
    pilot.set_defaults(handler=commands.cmd_autopilot)
    merge = sub.add_parser("merge", help="влить ветку запуска в текущую ветку")
    merge.add_argument("run_id")
    merge.add_argument("--squash", action="store_true")
    merge.set_defaults(handler=commands.cmd_merge)
    clean = sub.add_parser("clean", help="удалить worktree и ветку")
    clean.add_argument("run_id", nargs="?")
    clean.add_argument("--done", action="store_true", help="все влитые или пустые запуски этого репозитория")
    clean.set_defaults(handler=commands.cmd_clean)
    stats = sub.add_parser("stats", help="статистика по бэкендам")
    stats.add_argument("--since", type=int, default=30)
    stats.add_argument("--repo")
    stats.set_defaults(handler=commands.cmd_stats)
    turns = sub.add_parser("turns", help="отчёт о скорости узла по логу llama-server")
    turns.add_argument("--log", required=True, help="файл лога узла")
    turns.add_argument("--top", type=int, default=5, help="сколько самых долгих ходов показать")
    turns.set_defaults(handler=commands.cmd_turns)
    _add_bench(sub)
    worker_test = sub.add_parser("worker-test", help="приёмочные тесты исполнителя (вызывает его обёртка)")
    worker_test.add_argument("run_id")
    worker_test.set_defaults(handler=commands.cmd_worker_test)
    ui = sub.add_parser("ui", help="локальная веб-панель: статистика, узлы, запуски")
    ui.add_argument("--port", type=int, default=webui.DEFAULT_PORT)
    ui.add_argument("--no-open", action="store_true", help="не открывать браузер")
    ui.set_defaults(handler=commands.cmd_ui)


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(prog="delegate", description="Claude проектирует, кластер пишет и ревьюит код.")
    parser.add_argument("--env-file", default=str(DEFAULT_ENV_FILE), help="путь к cluster.env")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=JsonArgumentParser)
    _add_run(sub)
    _add_others(sub)
    return parser


def _print(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=1), flush=True)


def _on_signal(signum: int, frame: object) -> None:
    procs.stop_all()  # before unwinding: worker threads of `auto` may hold children too
    raise Interrupted(signal.Signals(signum).name)


def _crash(exc: Exception) -> dict:
    log = state_root() / "crash.log"
    try:
        append_private(log, "".join(traceback.format_exception(exc)))
    except OSError:
        log = None
    return {"status": "error", "error": f"внутренняя ошибка {type(exc).__name__}: {exc}", "log": str(log) if log else None}


def keep_awake(command: str) -> None:
    """Long commands keep the Mac awake until this process exits: asleep, the step timeouts stop counting
    (monotonic clock) and a run hangs for hours. -s holds only on AC power; closing the lid still sleeps."""
    if sys.platform != "darwin" or command not in KEEP_AWAKE:
        return
    try:
        subprocess.Popen([CAFFEINATE, "-i", "-s", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass  # no caffeinate: the run still works, it just may sleep


def main(argv: list[str] | None = None) -> int:
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
    try:
        args = build_parser().parse_args(argv)
        keep_awake(args.command)
        payload, code = args.handler(args)
    except DelegateError as exc:
        payload, code = {"status": "error", "error": str(exc)}, commands.EXIT_INPUT
    except (KeyboardInterrupt, Interrupted):
        procs.stop_all()
        payload, code = {"status": "error", "error": "прервано сигналом"}, EXIT_INTERRUPTED
    except Exception as exc:  # last resort: JSON instead of a traceback (HANDOFF MEDIUM 8)
        payload, code = _crash(exc), commands.EXIT_INPUT
    _print(payload)
    return code
