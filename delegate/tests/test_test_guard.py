"""L5-1: a step weakens tests by removing a test file/test or adding a skip — pure text check."""
import pytest

from localai.test_guard import (
    check_tests,
    is_test_file,
    skip_count,
    test_names as counted_names,
    weakened,
)


def test_removed_go_test_function_is_reported():
    old = "func TestAdd(t *testing.T) {\n\tassert()\n}\n"
    new = ""

    assert weakened("app/pkg/suite_test.go", old, new) == \
        ("app/pkg/suite_test.go: ослабление тестов: удалены TestAdd",)

    suite_old = "func (s *S) TestMul(t *testing.T) {\n}\n"
    suite_new = ""

    assert weakened("app/pkg/suite_test.go", suite_old, suite_new) == \
        ("app/pkg/suite_test.go: ослабление тестов: удалены TestMul",)


def test_removed_python_test_and_test_class_are_reported():
    old = "def test_add(a):\n    assert a == 1\n\n\nclass TestMul:\n    pass\n"
    new = ""

    assert weakened("tests/test_calc.py", old, new) == \
        ("tests/test_calc.py: ослабление тестов: удалены TestMul, test_add",)


def test_removed_dart_test_and_ts_it_are_reported_by_title():
    old_dart = "test('adds numbers', (e) {});\n"
    new_dart = "test('subtracts numbers', (e) {});\n"

    assert weakened("lib/calc_test.dart", old_dart, new_dart) == \
        ("lib/calc_test.dart: ослабление тестов: удалены test(adds numbers)",)

    old_ts = "it('adds numbers', () => expect(1).toBe(1));\n"
    new_ts = "it('subtracts numbers', () => expect(1).toBe(1));\n"

    assert weakened("web/src/calc.test.ts", old_ts, new_ts) == \
        ("web/src/calc.test.ts: ослабление тестов: удалены it(adds numbers)",)


def test_renamed_test_counts_as_removal():
    old = "func TestAdd(t *testing.T) {}\n"
    new = "func TestSum(t *testing.T) {}\n"

    assert weakened("app/pkg/suite_test.go", old, new) == \
        ("app/pkg/suite_test.go: ослабление тестов: удалены TestAdd",)


def test_added_tests_only_are_not_weakening():
    old = "func TestAdd(t *testing.T) {}\n"
    new = "func TestAdd(t *testing.T) {}\n\nfunc TestSub(t *testing.T) {}\n"
    path = "app/pkg/suite_test.go"

    assert counted_names(path, new) == {"TestAdd": 1, "TestSub": 1}
    assert counted_names(path, old) - counted_names(path, new) == {}
    assert weakened(path, old, new) == ()


@pytest.mark.parametrize(
    "path, old, new",
    [
        ("app/pkg/suite_test.go", "func TestAdd(t *testing.T) {}\n",
         "func TestAdd(t *testing.T) { t.Skip(\"временно\") }\n"),
        ("tests/test_calc.py", "def test_add(a):\n    assert a == 1\n",
         "import pytest\n\n\n@pytest.mark.skip\ndef test_add(a):\n    assert a == 1\n"),
        ("tests/test_calc.py", "def test_add(a):\n    assert a == 1\n",
         "def test_add(a):\n    pytest.skip(\"временно\")\n    assert a == 1\n"),
        ("lib/calc_test.dart", "test('adds', (e) {});\n",
         "test('adds', (e) {}, skip: true);\n"),
        ("web/src/calc.test.ts", "it('adds', () => {});\n",
         "it('adds', () => {});\nit.skip('adds twice', () => {});\n"),
        ("web/src/calc.spec.tsx", "test('adds', () => {});\n",
         "test('adds', () => {});\nxit('adds twice', () => {});\n"),
    ],
)
def test_added_skip_is_reported_per_language(path, old, new):
    assert weakened(path, old, new) == (f"{path}: ослабление тестов: добавлен пропуск (было 0, стало 1)",)


def test_dart_skip_false_or_null_is_not_a_skip():
    old = "test('adds', (e) {});\n"
    new_false = "test('adds', (e) {}, skip: false);\n"
    new_null = "test('adds', (e) {}, skip: null);\n"

    assert skip_count("lib/calc_test.dart", new_false) == 0
    assert skip_count("lib/calc_test.dart", new_null) == 0
    assert weakened("lib/calc_test.dart", old, new_false) == ()
    assert weakened("lib/calc_test.dart", old, new_null) == ()


def test_moved_existing_skip_is_not_weakening():
    old = "func TestAdd(t *testing.T) { t.SkipNow() }\n\nfunc TestSub(t *testing.T) {}\n"
    new = "func TestAdd(t *testing.T) {}\n\nfunc TestSub(t *testing.T) { t.SkipNow() }\n"

    assert weakened("app/pkg/suite_test.go", old, new) == ()


def test_new_test_file_with_a_skip_is_reported():
    new = "def test_add(a):\n    pytest.skip(\"временно\")\n    assert a == 1\n"

    assert weakened("tests/test_calc.py", None, new) == \
        ("tests/test_calc.py: ослабление тестов: добавлен пропуск (было 0, стало 1)",)


def test_deleted_test_file_is_reported_and_deleted_code_file_is_not():
    assert weakened("tests/test_calc.py", "def test_add(a):\n    assert a == 1\n", None) == \
        ("tests/test_calc.py: ослабление тестов: удалён файл тестов",)
    assert weakened("app/calc.py", "def add(a, b):\n    return a + b\n", None) == ()


def test_skip_in_a_non_test_file_is_ignored():
    new = "def add(a, b):\n    pytest.skip(\"временно\")\n    return a + b\n"

    assert is_test_file("tests/test_calc.py")
    assert not is_test_file("app/calc.py")
    assert skip_count("app/calc.py", new) == 0
    assert weakened("app/calc.py", None, new) == ()


def test_check_tests_collects_reasons_sorted_by_path():
    changes = [
        ("b/app/pkg/suite_test.go", "func TestAdd(t *testing.T) {}\n", None),
        ("a/tests/test_calc.py", "def test_add(a):\n    pass\n", "def test_add(a):\n    pass\n"),
        ("a/tests/test_calc.py", "def test_add(a):\n    pass\n",
         "def test_add(a):\n    pytest.skip()\n    pass\n"),
        ("z/app/other.py", "def add(a, b):\n    return a + b\n", "def add(a, b):\n    return a - b\n"),
    ]

    assert check_tests(changes) == (
        "a/tests/test_calc.py: ослабление тестов: добавлен пропуск (было 0, стало 1)",
        "b/app/pkg/suite_test.go: ослабление тестов: удалён файл тестов",
    )
