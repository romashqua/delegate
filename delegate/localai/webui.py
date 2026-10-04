"""`delegate ui`: a read-only local dashboard (stats, nodes, runs), stdlib only.

Binds 127.0.0.1 only and answers only to a loopback Host header (DNS rebinding) and never to
requests a browser marks as cross-site (Sec-Fetch-Site). /api/* also needs a random per-launch
token that lives only in this process and the browser's URL fragment: sandboxed test commands may
reach localhost, and without it they could read other runs' metadata they cannot read on disk.
Every route is GET and only reads; /api/live probes slot locks exactly like `delegate ps`, one at a
time so that two tabs never see each other's probes as busy slots. /api/stream pushes the same live
snapshot as server-sent events (see webstream.py).
"""
from __future__ import annotations

import hmac
import json
import re
import secrets
import sys
import threading
import traceback
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import parse_qs, urlsplit

from . import bench, webstream
from .backends import probe_all
from .config import Backend, ClusterConfig
from .errors import DelegateError, Interrupted
from .ps import ps_report
from .sandbox_policy import DASHBOARD_PORT
from .stats import recent_runs, stats_report

HOST = "127.0.0.1"
DEFAULT_PORT = DASHBOARD_PORT  # sandboxed test commands cannot reach it (sandbox_policy.local_ports)
DEFAULT_SINCE_DAYS = 30
MAX_SINCE_DAYS = 365
MAX_RUNS = 500
SOCKET_TIMEOUT_S = 10
TOKEN_HEADER = "X-Delegate-Token"
SINCE_PATTERN = re.compile(r"[0-9]{1,3}")
ALLOWED_FETCH_SITES = frozenset({"", "same-origin", "none"})  # "": no header (curl, old browsers)
WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/live.js": ("live.js", "text/javascript; charset=utf-8"),
    "/bench.js": ("bench.js", "text/javascript; charset=utf-8"),
}
STREAM_PATH = "/api/stream"
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
}
Query = dict[str, list[str]]


class Sampler(Protocol):
    def sample(self, backends: tuple[Backend, ...]) -> list[dict]: ...


class BadRequest(ValueError):
    """A query parameter the dashboard never sends; answered with 400."""


def _since(query: Query) -> int:
    raw = query.get("since", [str(DEFAULT_SINCE_DAYS)])[-1]
    if not SINCE_PATTERN.fullmatch(raw) or not 1 <= int(raw) <= MAX_SINCE_DAYS:
        raise BadRequest(f"since: целое число дней от 1 до {MAX_SINCE_DAYS}")
    return int(raw)


def _repo(query: Query) -> str | None:
    """Compared verbatim with the repo paths stored in run states; never touches the filesystem."""
    return query.get("repo", [""])[-1] or None


_LIVE_LOCK = threading.Lock()


def live_report(cfg: ClusterConfig, sampler: Sampler) -> dict:
    """Node health, llama-server slots with live tok/s, and `delegate ps`. NVIDIA itself is never
    contacted: only the local gateway."""
    probes = probe_all(cfg.backends, cloud_allowed=True, upstream=False)
    nodes = sampler.sample(cfg.backends)
    with _LIVE_LOCK:
        ps = ps_report(cfg)
    backends = [
        {"name": p.name, "healthy": p.healthy, "model": p.model, "cloud": p.cloud, "detail": p.detail,
         "slots": ps["slots"][p.name]}
        for p in probes.values()
    ]
    return {"status": "ok", "backends": backends, "nodes": nodes, "runs": ps["runs"]}


def _routes(cfg: ClusterConfig, sampler: Sampler) -> dict[str, Callable[[Query], dict]]:
    return {
        "/api/stats": lambda q: stats_report(_since(q), _repo(q), with_daily=True),
        "/api/runs": lambda q: recent_runs(_since(q), _repo(q), MAX_RUNS),
        "/api/live": lambda q: live_report(cfg, sampler),
        "/api/bench": lambda q: {"history": bench.bench_history(bench.HISTORY_LIMIT)},  # limit read per request
    }


def _allowed_hosts(port: int) -> set[str]:
    hosts = {f"{HOST}:{port}", f"localhost:{port}"}
    return hosts | {HOST, "localhost"} if port == 80 else hosts  # browsers omit the default port


def _handler(cfg: ClusterConfig, token: str, sampler: Sampler) -> type[BaseHTTPRequestHandler]:
    routes = _routes(cfg, sampler)
    streams = threading.BoundedSemaphore(webstream.MAX_STREAMS)

    class Handler(BaseHTTPRequestHandler):
        server_version = "delegate-ui"
        sys_version = ""
        timeout = SOCKET_TIMEOUT_S  # an idle connection must not hold a thread forever

        def log_message(self, format: str, *args: object) -> None:
            pass  # stdout carries the command's JSON; access logs would only be noise

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            for name, value in {**SECURITY_HEADERS, "Content-Type": content_type}.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: HTTPStatus, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")  # NaN is not JSON
            self._send(status, body, "application/json; charset=utf-8")

        def _origin_ok(self) -> bool:
            host_ok = self.headers.get("Host", "") in _allowed_hosts(self.server.server_address[1])
            return host_ok and self.headers.get("Sec-Fetch-Site", "") in ALLOWED_FETCH_SITES

        def _token_ok(self) -> bool:
            return hmac.compare_digest(self.headers.get(TOKEN_HEADER, "").encode(), token.encode())

        def do_GET(self) -> None:
            if not self._origin_ok():
                self._json(HTTPStatus.FORBIDDEN, {"status": "error", "error": "только со страницы панели на localhost"})
                return
            url = urlsplit(self.path)
            if url.path in STATIC:
                name, content_type = STATIC[url.path]
                self._send(HTTPStatus.OK, (WEB_DIR / name).read_bytes(), content_type)
            elif (url.path in routes or url.path == STREAM_PATH) and not self._token_ok():
                self._json(HTTPStatus.UNAUTHORIZED, {"status": "error", "error": "нужен token из ссылки delegate ui"})
            elif url.path == STREAM_PATH:
                self._stream()
            elif url.path in routes:
                self._api(routes[url.path], parse_qs(url.query))
            else:
                self._json(HTTPStatus.NOT_FOUND, {"status": "error", "error": "нет такой страницы"})

        def _api(self, route: Callable[[Query], dict], query: Query) -> None:
            try:
                payload = route(query)
            except BadRequest as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"status": "error", "error": str(exc)})
            except DelegateError as exc:
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"status": "error", "error": str(exc)})
            except Exception as exc:  # the dashboard keeps serving; details go to the terminal
                traceback.print_exc(file=sys.stderr)
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"status": "error", "error": type(exc).__name__})
            else:
                self._json(HTTPStatus.OK, payload)

        def _stream(self) -> None:
            if not streams.acquire(blocking=False):
                self._json(HTTPStatus.TOO_MANY_REQUESTS, {"status": "error", "error": "слишком много открытых вкладок"})
                return
            try:
                self.send_response(HTTPStatus.OK)
                for name, value in {**SECURITY_HEADERS, "Content-Type": "text/event-stream; charset=utf-8"}.items():
                    self.send_header(name, value)
                self.end_headers()
                webstream.pump(self._write_flush, lambda: live_report(cfg, sampler), self.server.stopping,
                               webstream.STREAM_INTERVAL_S)
            except webstream.CLIENT_GONE:
                pass  # the tab was closed or reloaded
            finally:
                streams.release()

        def _write_flush(self, data: bytes) -> None:
            self.wfile.write(data)
            self.wfile.flush()

        def _refuse(self) -> None:
            self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"status": "error", "error": "панель только для чтения"})

        do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

    return Handler


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    token: str

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        self.stopping = threading.Event()  # ends open event streams; set before bind can fail
        super().__init__(address, handler)

    def shutdown(self) -> None:
        self.stopping.set()
        super().shutdown()

    def server_close(self) -> None:
        self.stopping.set()
        super().server_close()


def _default_sampler() -> Sampler:
    from .nodes_live import LiveSampler

    return LiveSampler()


def build_server(cfg: ClusterConfig, port: int, token: str | None = None,
                 sampler: Sampler | None = None) -> DashboardServer:
    secret = token or secrets.token_urlsafe(32)
    try:
        server = DashboardServer((HOST, port), _handler(cfg, secret, sampler or _default_sampler()))
    except OSError as exc:
        raise DelegateError(f"порт {port} занят или недоступен: {exc}") from exc
    server.token = secret
    return server


def serve(cfg: ClusterConfig, port: int, open_browser: bool) -> dict:
    """Blocks until Ctrl+C or SIGTERM, which is the normal way to stop the dashboard."""
    server = build_server(cfg, port)
    url = f"http://{HOST}:{server.server_address[1]}/"
    link = f"{url}#token={server.token}"  # the fragment never reaches a server log or a Referer
    print(f"delegate ui: {link}  (Ctrl+C — остановить)", file=sys.stderr, flush=True)
    if open_browser:
        webbrowser.open(link)
    try:
        server.serve_forever()
    except (Interrupted, KeyboardInterrupt):
        pass
    finally:
        server.server_close()
    return {"status": "ok", "url": url, "stopped": True}
