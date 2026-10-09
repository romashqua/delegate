from pathlib import Path

from localai.backends import probe_all, probe_backend
from localai.config import Backend


def _backend(name, url, health="/health", cloud=False, key_file=Path("/nonexistent")):
    return Backend(name, url, f"model-{name}", key_file, cloud, health)


def _key(tmp_path):
    key = tmp_path / "key"
    key.write_text("gw-key")
    key.chmod(0o600)
    return key


def test_llama_server_health_marks_backend_healthy(fake_backend):
    server = fake_backend()

    probe = probe_backend(_backend("mac", server.url))

    assert (probe.name, probe.healthy, probe.model, probe.cloud) == ("mac", True, "model-mac", False)
    assert server.requests[0]["path"] == "/health"


def test_local_node_health_carries_the_node_key(fake_backend, tmp_path):
    server = fake_backend()

    probe_backend(_backend("mac", server.url, key_file=_key(tmp_path)))

    assert server.requests[0]["headers"].get("Authorization") == "Bearer gw-key"


def test_local_node_health_without_readable_key_still_probes(fake_backend, tmp_path):
    server = fake_backend()

    probe = probe_backend(_backend("mac", server.url, key_file=tmp_path / "nokey"))

    assert probe.healthy
    assert "Authorization" not in server.requests[0]["headers"]


def test_litellm_liveliness_plus_one_token_upstream_ping(fake_backend, tmp_path):
    server = fake_backend("pong")

    probe = probe_backend(_backend("nvidia", server.url, "/health/liveliness", True, _key(tmp_path)))

    assert probe.healthy
    assert server.requests[0]["path"] == "/health/liveliness"
    ping = server.posts()[0]
    assert ping["path"] == "/v1/messages" and ping["body"]["max_tokens"] == 1


def test_geo_blocked_upstream_is_reported_not_just_down(fake_backend, tmp_path):
    server = fake_backend(451)

    probe = probe_backend(_backend("nvidia", server.url, "/health/liveliness", True, _key(tmp_path)))

    assert not probe.healthy
    assert "451" in probe.detail and "шлюз" in probe.detail and "гео" in probe.detail


def test_upstream_result_is_cached_to_spare_rpm(fake_backend, tmp_path):
    server = fake_backend("pong")
    backend = _backend("nvidia", server.url, "/health/liveliness", True, _key(tmp_path))

    probe_backend(backend)
    probe_backend(backend)

    assert len(server.posts()) == 1


def test_missing_gateway_key_is_reported(fake_backend, tmp_path):
    server = fake_backend()

    probe = probe_backend(_backend("nvidia", server.url, "/health/liveliness", True, tmp_path / "nokey"))

    assert not probe.healthy and "ключ" in probe.detail


def test_unreachable_backend_is_unhealthy(dead_host_port):
    probe = probe_backend(_backend("lenovo", f"http://{dead_host_port}"), timeout=1.0)

    assert not probe.healthy
    assert probe.detail


def test_http_error_is_reported(fake_backend):
    server = fake_backend(health_code=503)

    probe = probe_backend(_backend("mac", server.url))

    assert not probe.healthy and "503" in probe.detail


def test_probe_all_skips_cloud_when_repo_did_not_opt_in(fake_backend):
    mac, nvidia = fake_backend(), fake_backend()
    backends = (_backend("mac", mac.url), _backend("nvidia", nvidia.url, "/health/liveliness", cloud=True))

    probes = probe_all(backends, cloud_allowed=False)

    assert probes["mac"].healthy
    assert not probes["nvidia"].healthy and "облако" in probes["nvidia"].detail
    assert nvidia.requests == []



def test_upstream_is_not_contacted_without_opt_in_but_cache_is_reported(fake_backend, tmp_path):
    """Security review M1: `status` in a local-only repo must not reach NVIDIA."""
    server = fake_backend(451)
    backend = _backend("nvidia", server.url, "/health/liveliness", True, _key(tmp_path))

    quiet = probe_backend(backend, upstream=False)
    assert server.posts() == [] and quiet.healthy and "не проверялся" in quiet.detail

    probe_backend(backend)  # a cloud-on repo checks and caches the 451
    cached = probe_backend(backend, upstream=False)
    assert len(server.posts()) == 1 and "451" in cached.detail and not cached.healthy
