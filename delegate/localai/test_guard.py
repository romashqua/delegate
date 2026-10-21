"""A step's test-file changes: removed test files or tests, added skips — by file text only, no I/O."""
from __future__ import annotations

import re
from collections import Counter
from pathlib import PurePosixPath
from typing import Iterable

_TS_JS_EXTS = ("ts", "tsx", "js", "jsx", "mjs", "cjs")

# Test names, language by extension. re.MULTILINE: Go/Python are line-anchored.
GO_TEST_NAME = re.compile(r"^func\s+(?:\([^)]*\)\s*)?((?:Test|Benchmark|Fuzz|Example)\w*)\s*\(", re.MULTILINE)
PY_TEST_FUNC = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(", re.MULTILINE)
PY_TEST_CLASS = re.compile(r"^\s*class\s+(Test\w*)\b", re.MULTILINE)
DART_TEST_NAME = re.compile(r"\b(test|testWidgets|group)\(\s*(['\"])(.*?)\2", re.MULTILINE)
TS_TEST_NAME = re.compile(r"\b(it|test|describe)\(\s*(['\"`])(.*?)\2", re.MULTILINE)

# Skips, counted by non-overlapping matches; a moved skip (equal counts) is not a weakening.
GO_SKIP = re.compile(r"\.Skip(?:f|Now)?\(")
PY_SKIP = re.compile(r"pytest\.mark\.(?:skip|skipif|xfail)\b|\b(?:skip|skipif|xfail|skipTest)\(")
# (?!null\b|false\b) не хватает: \s* откатывается и lookahead видит пробел — пробел ведём внутрь lookahead'а.
DART_SKIP = re.compile(r"\bskip:(?!\s*(?:null|false)\b)")
TS_SKIP = re.compile(r"\.(?:skip|todo)\b|\bx(?:it|test|describe)\(")


def _language(name: str) -> str | None:
    if name.endswith("_test.go"):
        return "go"
    if name == "conftest.py" or name.endswith("_test.py") or (name.startswith("test_") and name.endswith(".py")):
        return "python"
    if name.endswith("_test.dart"):
        return "dart"
    if any(name.endswith(f".test.{ext}") or name.endswith(f".spec.{ext}") for ext in _TS_JS_EXTS):
        return "ts"
    return None


def is_test_file(path: str) -> bool:
    return _language(PurePosixPath(path).name) is not None


def test_names(path: str, text: str) -> Counter[str]:
    lang = _language(PurePosixPath(path).name)
    names: Counter[str] = Counter()
    if lang is None:
        return names
    if lang == "go":
        for m in GO_TEST_NAME.finditer(text):
            names[m.group(1)] += 1
    elif lang == "python":
        for m in PY_TEST_FUNC.finditer(text):
            names[m.group(1)] += 1
        for m in PY_TEST_CLASS.finditer(text):
            names[m.group(1)] += 1
    elif lang == "dart":
        for m in DART_TEST_NAME.finditer(text):
            names[f"{m.group(1)}({m.group(3)})"] += 1
    elif lang == "ts":
        for m in TS_TEST_NAME.finditer(text):
            names[f"{m.group(1)}({m.group(3)})"] += 1
    return names


def skip_count(path: str, text: str) -> int:
    lang = _language(PurePosixPath(path).name)
    if lang is None:
        return 0
    pattern = {"go": GO_SKIP, "python": PY_SKIP, "dart": DART_SKIP, "ts": TS_SKIP}[lang]
    return sum(1 for _ in pattern.finditer(text))


def weakened(path: str, old: str | None, new: str | None) -> tuple[str, ...]:
    if new is None:
        if is_test_file(path):
            return (f"{path}: ослабление тестов: удалён файл тестов",)
        return ()
    old = old or ""  # файла не было: тестов и пропусков в старом тексте не было
    if not is_test_file(path):
        return ()
    reasons = []
    removed = test_names(path, old) - test_names(path, new)
    if removed:
        reasons.append(f"{path}: ослабление тестов: удалены {', '.join(sorted(removed))}")
    before, after = skip_count(path, old), skip_count(path, new)
    if after > before:
        reasons.append(f"{path}: ослабление тестов: добавлен пропуск (было {before}, стало {after})")
    return tuple(reasons)


def check_tests(changes: Iterable[tuple[str, str | None, str | None]]) -> tuple[str, ...]:
    per_path: dict[str, list[str]] = {}
    for path, old, new in changes:
        per_path.setdefault(path, []).extend(weakened(path, old, new))
    return tuple(r for path in sorted(per_path) for r in per_path[path])
