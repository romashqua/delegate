import os

import pytest

from localai.errors import DelegateError
from localai.scope_rules import Scope, build_scope, is_artifact, is_forbidden


def test_scope_entries_resolve_relative_to_cwd_or_repo(repo):
    (repo / "src" / "pkg").mkdir(parents=True)
    cwd = repo / "src"

    scope = build_scope(repo, cwd, ["pkg", "docs/", "new_file.py", str(repo / "calc.py")], [])

    assert scope.entries == ("src/pkg/", "docs/", "src/new_file.py", "calc.py")


def test_repo_relative_entry_is_used_when_cwd_relative_does_not_exist(repo):
    (repo / "src").mkdir()

    scope = build_scope(repo, repo / "src", ["calc.py"], [])

    assert scope.entries == ("calc.py",)


def test_scope_outside_repo_is_rejected(repo, tmp_path):
    with pytest.raises(DelegateError, match="вне репозитория"):
        build_scope(repo, repo, [str(tmp_path / "elsewhere.py")], [])


def test_symlink_escaping_repo_is_rejected(repo, tmp_path):
    os.symlink(tmp_path, repo / "escape")

    with pytest.raises(DelegateError, match="вне репозитория"):
        build_scope(repo, repo, ["escape/x.py"], [])


@pytest.mark.parametrize("entry", [".", "./", ""])
def test_whole_repo_scope_is_rejected(repo, entry):
    with pytest.raises(DelegateError):
        build_scope(repo, repo, [entry], [])


@pytest.mark.parametrize("entry", [".git", ".git/config", "src/*.py", "a(b).py", "x\ny"])
def test_git_dir_and_glob_characters_are_rejected(repo, entry):
    with pytest.raises(DelegateError):
        build_scope(repo, repo, [entry], [])


def test_read_files_must_exist_be_regular_and_not_overlap_scope(repo):
    os.symlink(repo / "README.md", repo / "link.md")

    assert build_scope(repo, repo, ["calc.py"], ["docs/design.md"]).read == ("docs/design.md",)
    with pytest.raises(DelegateError, match="нет файла"):
        build_scope(repo, repo, ["calc.py"], ["missing.md"])
    with pytest.raises(DelegateError, match="симлинк"):
        build_scope(repo, repo, ["calc.py"], ["link.md"])
    with pytest.raises(DelegateError, match="каталог"):
        build_scope(repo, repo, ["calc.py"], ["docs"])
    with pytest.raises(DelegateError, match="--read"):
        build_scope(repo, repo, ["docs/"], ["docs/design.md"])


def test_empty_scope_is_rejected(repo):
    with pytest.raises(DelegateError, match="--scope"):
        build_scope(repo, repo, [], [])


@pytest.mark.parametrize(
    "path",
    [".gitignore", "src/.gitattributes", ".github/workflows/ci.yml", ".gitlab-ci.yml", ".claude/settings.json",
     "pkg/.claude/agents/x.md", ".env", "src/.env.local", ".envrc", ".aider.conf.yml", ".aiderignore",
     ".mcp.json", "CLAUDE.md", "AGENTS.md", ".husky/pre-commit", ".vscode/tasks.json", ".circleci/config.yml",
     "Jenkinsfile", ".pre-commit-config.yaml"],
)
def test_forbidden_paths(path):
    assert is_forbidden(path)


@pytest.mark.parametrize("path", ["src/app.py", "docs/github.md", "environment.py", "src/claude_client.py"])
def test_ordinary_paths_are_not_forbidden(path):
    assert not is_forbidden(path)


@pytest.mark.parametrize(
    "path",
    ["pkg/__pycache__/m.cpython-311.pyc", ".pytest_cache/v/cache/nodeids", ".coverage", "sub/.coverage.host.1",
     "web/node_modules/.cache/babel/x.json"],
)
def test_exact_artifacts(path):
    assert is_artifact(path)


@pytest.mark.parametrize(
    "path",
    [".coveragerc", ".coverage_extra", "__pycache__.py", ".aider.conf.yml", ".aiderignore", "node_modules/pkg/index.js",
     ".pytest_cache_evil", ".aider.tags.cache.v4/x"],
)
def test_artifact_list_has_no_prefix_matching(path):
    """Regression (HANDOFF MEDIUM 6): prefixes hid .coveragerc and .aider* edits."""
    assert not is_artifact(path)


def test_forbidden_path_is_allowed_only_when_named_explicitly():
    broad = Scope(("src/",), ())
    explicit = Scope((".github/", ".env.example"), ())

    assert broad.allows("src/app.py")
    assert not broad.allows("src/.env")
    assert explicit.allows(".github/workflows/ci.yml")
    assert explicit.allows(".env.example")
    assert not explicit.allows(".env")
    assert not broad.allows("srcx/app.py")



def test_configured_artifacts_are_exact_names():
    assert is_artifact(".venv/lib/x.py", (".venv", "uv.lock"))
    assert is_artifact("uv.lock", (".venv", "uv.lock"))
    assert not is_artifact(".venvx/a.py", (".venv",))
    assert not is_artifact("src/app.py", (".venv",))


@pytest.mark.parametrize("names", [[".env"], [".claude"], [".gitignore"], ["a/b"], ["*.log"], [".."]])
def test_artifact_names_cannot_cover_forbidden_paths(repo, names):
    with pytest.raises(DelegateError, match="local-ai.artifact"):
        build_scope(repo, repo, ["calc.py"], [], names)


def test_build_scope_keeps_valid_artifacts(repo):
    assert build_scope(repo, repo, ["calc.py"], [], [".venv", "uv.lock"]).artifacts == (".venv", "uv.lock")
