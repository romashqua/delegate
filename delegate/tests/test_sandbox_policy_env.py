"""sandbox_policy in isolation: the tool env and the HOME read/secret lists. No sandbox runs."""
from pathlib import Path

from localai.sandbox_policy import readable_paths, secret_paths, tool_env


def test_golangci_lint_cache_points_into_tmp(tmp_path):
    """golangci-lint run dies in the sandbox: its default cache lives in ~/Library/Caches, write-denied."""
    cache_dir = tool_env(tmp_path)["GOLANGCI_LINT_CACHE"]

    assert cache_dir.startswith(str(tmp_path))
    assert cache_dir == str(tmp_path / "cache" / "golangci-lint")


def test_pub_cache_is_readable(repo):
    """Dart/Flutter: the analyzer and `flutter test` need to find the project's pub dependencies."""
    assert Path.home() / ".pub-cache" in readable_paths(repo)


def test_pub_cache_credentials_stay_secret():
    """The pub.dev publish token is denied even though ~/.pub-cache is readable (deny-after-allow)."""
    assert Path.home() / ".pub-cache" / "credentials.json" in secret_paths()


def test_fvm_sdks_are_readable(repo):
    """Flutter via fvm: the main tree's package_config points flutter/flutter_test into ~/fvm/versions/<v>;
    without the read the analyzer sees no SDK packages (D14 base-test: 25 517 errors, uri_does_not_exist)."""
    paths = readable_paths(repo)
    assert Path.home() / "fvm" in paths
    assert Path.home() / ".fvm" in paths
