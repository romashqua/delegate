"""Backend health probes and the small JSON-over-HTTP client shared with the reviewer."""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

from .config import Backend, load_key
from .errors import DelegateError
from .paths import state_root
from .procs import write_private

PROBE_TIMEOUT_S = 3.0
UPSTREAM_TIMEOUT_S = 20.0
UPSTREAM_TTL_S = 300  # one probe request per 5 minutes out of NVIDIA's 40 RPM
ANTHROPIC_VERSION = "2023-06-01"
NETWORK_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError)


@dataclass(frozen=True)
class Probe:
    name: str
    healthy: bool
    model: str
    cloud: bool
    detail: str


def http_json(url: str, *, headers: Mapping[str, str], timeout: float, payload: dict | None = None) -> object:
    """GET (payload None) or POST JSON; raises the urllib/http errors listed in NETWORK_ERRORS or ValueError."""
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # URLs come only from cluster.env
        return json.loads(response.read().decode("utf-8"))


def _http_ok(url: str, timeout: float, key: str | None = None) -> str | None:
    """GET a health endpoint, with the Bearer key when given; returns an error text or None."""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}"
    except NETWORK_ERRORS as exc:
        return str(getattr(exc, "reason", exc)) or type(exc).__name__
    return None


def node_engine(backend: Backend, key: str, timeout: float) -> str:
    """"mtplx" or "llama" by the node's /health body: MTPLX reports its generation_mode, llama-server only a
    status. Raises the NETWORK_ERRORS or ValueError of http_json."""
    reply = http_json(f"{backend.base_url}/health", headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
    return "mtplx" if isinstance(reply, dict) and "generation_mode" in reply else "llama"


def _upstream_error(backend: Backend, key: str, timeout: float) -> str | None:
    """One-token request through the gateway: LiteLLM liveliness says nothing about NVIDIA itself."""
    headers = {"Authorization": f"Bearer {key}", "anthropic-version": ANTHROPIC_VERSION}
    payload = {"model": backend.model, "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}]}
    try:
        http_json(f"{backend.base_url}/v1/messages", headers=headers, timeout=UPSTREAM_TIMEOUT_S, payload=payload)
    except urllib.error.HTTPError as exc:
        body = exc.read()[:400].decode("utf-8", errors="replace")
        if exc.code == 451 or "451" in body or "Unavailable For Legal Reasons" in body:
            return "шлюз LiteLLM жив, но NVIDIA отвечает 451 (гео-блокировка сети): облачный исполнитель недоступен"
        return f"шлюз жив, апстрим ответил HTTP {exc.code}: {body[:200]}"
    except (*NETWORK_ERRORS, ValueError) as exc:
        return f"шлюз жив, апстрим не ответил: {exc}"
    return None


def _cached(path: Path) -> tuple[bool, str | None]:
    """(fresh, error) from the last upstream check."""
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(cached["checked_at"]) < UPSTREAM_TTL_S:
            error = cached["error"]
            return True, error if isinstance(error, str) else None
    except (OSError, ValueError, KeyError, TypeError):
        pass  # missing or stale cache
    return False, None


def _cached_upstream(backend: Backend, timeout: float, contact: bool) -> str | None:
    path = state_root() / "upstream" / f"{backend.name}.json"
    fresh, error = _cached(path)
    if fresh:
        return error
    if not contact:
        return None
    try:
        error = _upstream_error(backend, load_key(backend.key_file), timeout)
    except DelegateError as exc:
        return f"ключ шлюза: {exc}"
    write_private(path, json.dumps({"checked_at": time.time(), "error": error}))
    return error


def _node_key(backend: Backend) -> str | None:
    """llama-server answers /health without a key, MTPLX only with one; an unreadable key is reported by the run."""
    if backend.cloud:
        return None
    try:
        return load_key(backend.key_file)
    except DelegateError:
        return None


def probe_backend(backend: Backend, timeout: float = PROBE_TIMEOUT_S, upstream: bool = True) -> Probe:
    """upstream=False: only the local gateway is contacted (a repo without cloud opt-in); a fresh
    cached upstream verdict is still reported."""
    error = _http_ok(f"{backend.base_url}{backend.health_path}", timeout, _node_key(backend))
    if error is None and backend.cloud:
        error = _cached_upstream(backend, timeout, contact=upstream)
        if error is None and not upstream:
            return Probe(backend.name, True, backend.model, True, "шлюз жив; NVIDIA не проверялся (облако выключено)")
    return Probe(backend.name, error is None, backend.model, backend.cloud, error or "ok")


def _skipped(backend: Backend) -> Probe:
    return Probe(backend.name, False, backend.model, True, "облако выключено в этом репозитории (delegate cloud on)")


def probe_all(backends: Iterable[Backend], cloud_allowed: bool, upstream: bool = True) -> dict[str, Probe]:
    """Probe in parallel; cloud backends are not even contacted unless the repo opted in."""
    items = tuple(backends)
    live = [b for b in items if cloud_allowed or not b.cloud]
    with ThreadPoolExecutor(max_workers=max(1, len(live))) as pool:
        probed = dict(zip((b.name for b in live), pool.map(lambda b: probe_backend(b, upstream=upstream), live)))
    return {b.name: probed.get(b.name) or _skipped(b) for b in items}
