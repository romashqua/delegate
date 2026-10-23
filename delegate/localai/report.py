"""The JSON report of a run and the short Russian instruction (`next`) for the architect."""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from . import gitops
from .auto_state import AutoState
from .errors import DelegateError
from .outcome import effective_round
from .paths import BRIEF_FILE
from .state import Round, RunState, run_dir

NEXT = {
    "ok": "Тесты зелёные, ревью пройдено. Посмотри git diff {base}...{branch}, затем delegate merge {id}",
    "unverified": "Тестов не было: внимательно прочитай git diff {base}...{branch}, затем delegate merge {id}",
    "unreviewed": "Ревью не получилось (см. notes): сам прочитай git diff {base}...{branch}, затем delegate merge {id}",
    "review_concerns": "Ревьюер возражает (review.issues): оцени замечания, поправь в {wt} или прими как есть; "
                       "затем delegate merge {id}",
    "tests_failed": "Тесты не прошли (test_tail): уточни спецификацию и запусти заново или доделай в {wt}; "
                    "отказаться — delegate clean {id}",
    "timed_out": "Исполнитель не уложился во время даже с продолжениями и мог не закончить: прочитай "
                 "git diff {base}...{branch} целиком и сверь со спецификацией, затем delegate merge {id}",
    "no_changes": "Исполнитель ничего не изменил: уточни спецификацию или сделай сам; delegate clean {id}",
    "scope_violation": "Исполнитель вышел за --scope (outside_scope): ничего не мержи, разберись в {wt}, "
                       "затем delegate clean {id}",
    "question": "Исполнитель спрашивает (questions): ответь через delegate answer {id} \"...\"",
    "cluster_down": "Нет живых исполнителей (notes): сделай задачу сам или подними узлы, проверь delegate status",
    "needs_human": "Задача не сошлась (notes, arbiter): нужен человек; ветка {branch}, отказаться — delegate clean {id}",
    "error": "Сбой (error, логи в log_dir): исправь причину и запусти заново; delegate clean {id}",
}
MAX_TAIL_CHARS = 4000


def _round_view(round_: Round) -> dict:
    review = round_.review
    return {
        "index": round_.index,
        "by": round_.by,
        "worker_ok": round_.worker_ok,
        "worker_timed_out": round_.worker_timed_out,
        "rechecked": round_.rechecked,
        "changed": list(round_.changed),
        "ignored": list(round_.ignored),
        "violations": list(round_.violations),
        "commit": round_.commit[:12] if round_.commit else None,
        "tests_passed": round_.tests_passed,
        "integration_passed": round_.integration_passed,
        "test_changes": list(round_.test_changes),
        "review": None if review is None else {"verdict": review.verdict, "backend": review.backend},
        "seconds": round_.seconds,
    }


def _branch_facts(state: RunState) -> tuple[list[str], str]:
    wt = Path(state.worktree) if state.worktree else None
    if wt is None or not wt.is_dir() or state.head == state.base_commit:
        return [], ""
    try:
        changed = gitops.changed_files(wt, state.base_commit, state.head)
        return list(changed), gitops.diffstat(wt, state.base_commit, state.head)
    except DelegateError as exc:
        return [], f"(недоступно: {exc})"


def _optional(state: RunState) -> dict:
    extra: dict = {}
    current = effective_round(state)
    if state.status in ("tests_failed", "needs_human") and current and current.test_tail:
        extra["test_tail"] = current.test_tail[-MAX_TAIL_CHARS:]
    if state.scout is not None:
        brief = run_dir(state.run_id) / BRIEF_FILE
        extra["scout"] = {**asdict(state.scout), "brief": str(brief) if brief.is_file() else None}
    if state.arbiter is not None:
        extra["arbiter"] = asdict(state.arbiter)
    if state.error:
        extra["error"] = state.error
    return extra


def build_report(state: RunState) -> dict:
    status = state.status or "error"
    changed, diffstat = _branch_facts(state)
    last = state.rounds[-1] if state.rounds else None
    reviewed = next((r.review for r in reversed(state.rounds) if r.review is not None), None)
    names = {"id": state.run_id, "branch": state.branch, "base": state.base_ref, "wt": state.worktree}
    return {
        "status": status,
        "run_id": state.run_id,
        "branch": state.branch or None,
        "worktree": state.worktree or None,
        "worker": asdict(state.worker) if state.worker else None,
        "reviewer": asdict(state.reviewer) if state.reviewer else None,
        "rounds": [_round_view(r) for r in state.rounds],
        "questions": [asdict(qa) for qa in state.questions],
        "changed_files": changed,
        "outside_scope": list(last.violations) if last else [],
        "diffstat": diffstat,
        "review": None if reviewed is None else {"verdict": reviewed.verdict, "issues": list(reviewed.issues)},
        "notes": list(state.notes),
        **_optional(state),
        "next": NEXT[status].format(**names),
        "log_dir": str(run_dir(state.run_id) / "logs"),
    }


AUTO_NEXT = {
    "ok": "Все задачи влиты, тесты и ревью пройдены (final_review): git diff {base}...{branch}, затем delegate merge {id}",
    "unverified": "Всё влито, тестов не было: прочитай git diff {base}...{branch}, затем delegate merge {id}",
    "tests_failed": "Полный прогон тестов упал (tests.tail): разберись в {wt}; отказаться — delegate clean {id}",
    "needs_human": "Не всё сошлось (tasks, final_review, notes): влитое лежит в {branch}; задачи разбирай по run_id",
    "error": "Сбой планирования или запуска (error, логи в log_dir); delegate clean {id}",
}


def build_auto_report(state: AutoState) -> dict:
    status = state.status or "error"
    names = {"id": state.auto_id, "branch": state.branch, "base": state.base_ref, "wt": state.worktree}
    tests = None if state.tests_passed is None else {"passed": state.tests_passed, "tail": state.test_tail[-MAX_TAIL_CHARS:]}
    final = None if state.final_verdict is None else {"verdict": state.final_verdict, "summary": state.final_summary}
    report = {
        "status": status,
        "auto_id": state.auto_id,
        "branch": state.branch,
        "worktree": state.worktree,
        "tasks": [asdict(task) for task in state.tasks],
        "merged": [task.id for task in state.tasks if task.merged],
        "tests": tests,
        "final_review": final,
        "direct": state.direct,
        "scout": asdict(state.scout) if state.scout else None,
        "notes": list(state.notes),
        "next": AUTO_NEXT.get(status, AUTO_NEXT["error"]).format(**names),
        "log_dir": str(run_dir(state.auto_id) / "logs"),
    }
    return {**report, **({"error": state.error} if state.error else {})}
