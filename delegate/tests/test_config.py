import os
from pathlib import Path

import pytest

from localai.config import load_config, load_key, parse_env
from localai.errors import DelegateError

FULL_ENV = """
# comment
MAC_NODE=127.0.0.1:8080
MAC_MODEL=qwen3.8-27b
LENOVO_NODE=100.64.0.2:8080
LENOVO_MODEL="qwen3.8-flash-next"
LOCAL_AI_KEY_FILE=~/.config/local-ai/api_key
NVIDIA_PROXY=127.0.0.1:4000
NVIDIA_MODEL=glm
"""


def _write(tmp_path, text):
    path = tmp_path / "cluster.env"
    path.write_text(text, encoding="utf-8")
    return path


def test_parse_env_skips_comments_and_strips_quotes():
    assert parse_env("# c\n\nA=1\nB=\"two\"\nC = '3'\n") == {"A": "1", "B": "two", "C": "3"}


def test_parse_env_rejects_line_without_equals():
    with pytest.raises(DelegateError, match="без '='"):
        parse_env("JUSTKEY\n")


def test_parse_env_rejects_bad_variable_name():
    with pytest.raises(DelegateError, match="имя"):
        parse_env("bad-name=1\n")


def test_load_config_builds_the_three_free_backends_in_fixed_order(tmp_path):
    cfg = load_config(_write(tmp_path, FULL_ENV))

    assert [b.name for b in cfg.backends] == ["mac", "lenovo", "nvidia"]
    mac, lenovo, nvidia = cfg.backends
    assert (mac.base_url, mac.model, mac.cloud, mac.health_path) == ("http://127.0.0.1:8080", "qwen3.8-27b", False, "/health")
    assert lenovo.model == "qwen3.8-flash-next"
    assert (nvidia.base_url, nvidia.cloud, nvidia.health_path) == ("http://127.0.0.1:4000", True, "/health/liveliness")
    assert mac.key_file == nvidia.key_file == Path("~/.config/local-ai/api_key").expanduser()


def test_cloud_backends_are_optional(tmp_path):
    cfg = load_config(_write(tmp_path, "MAC_NODE=127.0.0.1:8080\nMAC_MODEL=m\n"))

    assert [b.name for b in cfg.backends] == ["mac"]
    assert cfg.get("nvidia") is None


def test_half_configured_backend_names_missing_variable(tmp_path):
    with pytest.raises(DelegateError, match="LENOVO_MODEL"):
        load_config(_write(tmp_path, "MAC_NODE=127.0.0.1:8080\nMAC_MODEL=m\nLENOVO_NODE=h:1\n"))


def test_config_without_local_backend_is_rejected(tmp_path):
    with pytest.raises(DelegateError, match="MAC_NODE"):
        load_config(_write(tmp_path, "NVIDIA_PROXY=127.0.0.1:4000\nNVIDIA_MODEL=glm\n"))


@pytest.mark.parametrize("node", ["127.0.0.1", "host:0", "host:70000", "http://h:80", "h st:80"])
def test_node_must_be_host_and_port(tmp_path, node):
    with pytest.raises(DelegateError, match="host:port"):
        load_config(_write(tmp_path, f"MAC_NODE={node}\nMAC_MODEL=m\n"))


def test_model_name_is_validated(tmp_path):
    with pytest.raises(DelegateError, match="MAC_MODEL"):
        load_config(_write(tmp_path, "MAC_NODE=h:1\nMAC_MODEL=bad model;rm\n"))


def test_missing_config_file_explains_how_to_create_it(tmp_path):
    with pytest.raises(DelegateError, match="cluster.env.example"):
        load_config(tmp_path / "absent.env")


def test_claude_bin_is_optional_and_expanded(tmp_path):
    cfg = load_config(_write(tmp_path, "MAC_NODE=h:1\nMAC_MODEL=m\nCLAUDE_BIN=~/bin/claude\n"))

    assert cfg.claude_bin == str(Path("~/bin/claude").expanduser())


def _key(tmp_path, text, mode=0o600):
    path = tmp_path / "key"
    path.write_text(text)
    os.chmod(path, mode)
    return path


def test_load_key_strips_whitespace(tmp_path):
    assert load_key(_key(tmp_path, "abc\n")) == "abc"


def test_load_key_rejects_empty_file(tmp_path):
    with pytest.raises(DelegateError, match="пустой"):
        load_key(_key(tmp_path, "\n"))


def test_load_key_rejects_key_readable_by_others(tmp_path):
    with pytest.raises(DelegateError, match="chmod 600"):
        load_key(_key(tmp_path, "abc", mode=0o644))


def test_load_key_rejects_multiline_key(tmp_path):
    with pytest.raises(DelegateError, match="одной строкой"):
        load_key(_key(tmp_path, "abc\ndef\n"))


def test_load_key_reports_missing_file(tmp_path):
    with pytest.raises(DelegateError, match="не читается"):
        load_key(tmp_path / "missing")


def test_slots_default_per_backend_and_review_slots(tmp_path):
    cfg = load_config(_write(tmp_path, FULL_ENV))

    assert [(b.name, b.worker_slots, b.review_slots) for b in cfg.backends] == [
        ("mac", 1, 1), ("lenovo", 1, 1), ("nvidia", 2, 2)]


def test_local_slots_are_total_llama_server_slots(tmp_path):
    cfg = load_config(_write(tmp_path, FULL_ENV + "MAC_SLOTS=4\nLENOVO_SLOTS=1\nNVIDIA_SLOTS=3\n"))

    assert (cfg.get("mac").worker_slots, cfg.get("mac").review_slots) == (3, 1)
    assert (cfg.get("lenovo").worker_slots, cfg.get("lenovo").review_slots) == (1, 1)
    assert (cfg.get("nvidia").worker_slots, cfg.get("nvidia").review_slots) == (3, 3)


@pytest.mark.parametrize("value", ["0", "9", "x", "-1"])
def test_slots_are_validated(tmp_path, value):
    with pytest.raises(DelegateError, match="LENOVO_SLOTS"):
        load_config(_write(tmp_path, FULL_ENV + f"LENOVO_SLOTS={value}\n"))


def test_paid_cloud_variables_are_ignored(tmp_path):
    text = FULL_ENV + "FIREWORKS_BASE_URL=https://api.fireworks.ai/inference\nFIREWORKS_MODEL=m\nFIREWORKS_KEY_FILE=/k\n"

    assert [b.name for b in load_config(_write(tmp_path, text)).backends] == ["mac", "lenovo", "nvidia"]


def test_gpu_node_is_a_local_backend_with_one_slot_by_default(tmp_path):
    cfg = load_config(_write(tmp_path, "GPU_NODE=10.5.0.20:8080\nGPU_MODEL=qwen3.8-27b\n"))

    gpu = cfg.get("gpu")
    assert [b.name for b in cfg.backends] == ["gpu"]
    assert (gpu.base_url, gpu.cloud, gpu.health_path) == ("http://10.5.0.20:8080", False, "/health")
    assert (gpu.worker_slots, gpu.review_slots) == (1, 1)


def test_node_context_is_optional_and_read_from_ctx_variable(tmp_path):
    cfg = load_config(_write(tmp_path, FULL_ENV + "GPU_NODE=10.5.0.20:8080\nGPU_MODEL=m\nGPU_CTX=131072\n"))

    assert cfg.get("gpu").context == 131072
    assert cfg.get("mac").context is None


@pytest.mark.parametrize("value", ["0", "1000", "x", "-1", "99999999"])
def test_node_context_is_validated(tmp_path, value):
    with pytest.raises(DelegateError, match="GPU_CTX"):
        load_config(_write(tmp_path, f"GPU_NODE=10.5.0.20:8080\nGPU_MODEL=m\nGPU_CTX={value}\n"))


def test_gpu_node_comes_first_among_backends(tmp_path):
    cfg = load_config(_write(tmp_path, FULL_ENV + "GPU_NODE=10.5.0.20:8080\nGPU_MODEL=m\n"))

    assert [b.name for b in cfg.backends] == ["gpu", "mac", "lenovo", "nvidia"]
