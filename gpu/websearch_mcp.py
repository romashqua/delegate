#!/usr/bin/env python3
"""MCP stdio server for llama-server's chat: web_search (local SearXNG) and fetch_url.

    llama-server --mcp-servers-config ~/ai/mcp-servers.json  →  tools websearch_web_search, websearch_fetch_url

Stdlib only (newline-delimited JSON-RPC 2.0 over stdin/stdout). fetch_url talks only to public addresses:
every hop (redirects included) is resolved once, refused if any address is private/loopback/link-local,
and the connection goes to that resolved address, so DNS rebinding cannot reach the LAN or 127.0.0.1.
"""
from __future__ import annotations

import html
import http.client
import ipaddress
import json
import os
import socket
import ssl
import sys
import urllib.parse
import urllib.request
from html.parser import HTMLParser

SEARXNG_URL = os.environ.get("SEARXNG_URL", "http://127.0.0.1:8888")
DEFAULT_RESULTS = 5
MAX_RESULTS = 20
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_TEXT_CHARS = 20000
MAX_REDIRECTS = 5
TIMEOUT_S = 15
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) local-ai-websearch/1.0"
PROTOCOL_VERSION = "2025-06-18"
SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe"}
BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "pre",
              "blockquote", "title", "header", "footer", "table", "ul", "ol"}

TOOLS = [
    {
        "name": "web_search",
        "description": "Search the web (Google, Bing, Wikipedia and others via a local SearXNG). Returns titles, URLs "
                       "and snippets. Use for current events, docs, versions, facts you are unsure of.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "max_results": {"type": "integer", "description": f"1-{MAX_RESULTS}, default {DEFAULT_RESULTS}"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fetch_url",
        "description": "Fetch a public web page (http/https) and return its readable text, truncated to "
                       f"{MAX_TEXT_CHARS} characters. Use after web_search to read a result.",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "Absolute http(s) URL"}},
            "required": ["url"],
        },
    },
]


class ToolError(Exception):
    """A failure reported back to the model as a tool result, not a protocol error."""


def is_public_ip(addr: str) -> bool:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def resolve_public(host: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ToolError(f"cannot resolve {host}: {exc}") from exc
    addrs = [info[4][0] for info in infos]
    if not addrs:
        raise ToolError(f"cannot resolve {host}")
    if not all(is_public_ip(a) for a in addrs):
        raise ToolError(f"{host} points to an internal address; only public sites can be fetched")
    return addrs[0]


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self.skip += 1
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(page: str) -> str:
    parser = _HTMLText()
    parser.feed(page)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


def _connection(scheme: str, host: str, port: int, ip: str) -> http.client.HTTPConnection:
    """A connection to the already-vetted address, keeping Host and TLS SNI/verification for the real name."""
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=TIMEOUT_S, context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=TIMEOUT_S)
    raw = socket.create_connection((ip, port), timeout=TIMEOUT_S)
    conn.sock = conn._context.wrap_socket(raw, server_hostname=host) if scheme == "https" else raw
    return conn


def _split(url: str) -> tuple[str, str, int, str]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ToolError("only absolute http(s) URLs can be fetched")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
    return parts.scheme, parts.hostname, port, path


def _decode(body: bytes, content_type: str) -> str:
    charset = "utf-8"
    for param in content_type.split(";")[1:]:
        key, _, value = param.strip().partition("=")
        if key.lower() == "charset" and value:
            charset = value.strip('"')
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def fetch_url(url: str) -> str:
    for _ in range(MAX_REDIRECTS + 1):
        scheme, host, port, path = _split(url)
        conn = _connection(scheme, host, port, resolve_public(host, port))
        try:
            conn.request("GET", path, headers={"User-Agent": USER_AGENT, "Accept": "text/html,text/plain,*/*;q=0.5"})
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
                url = urllib.parse.urljoin(url, resp.getheader("Location"))
                continue
            if resp.status >= 400:
                raise ToolError(f"HTTP {resp.status} from {host}")
            content_type = resp.getheader("Content-Type", "")
            if not any(t in content_type for t in ("text/", "html", "json", "xml")) and content_type:
                raise ToolError(f"not a text page ({content_type})")
            text = _decode(resp.read(MAX_BODY_BYTES), content_type)
        except (OSError, http.client.HTTPException) as exc:
            raise ToolError(f"fetch failed: {exc}") from exc
        finally:
            conn.close()
        if "html" in content_type or text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
            text = html_to_text(text)
        cut = "\n[…truncated]" if len(text) > MAX_TEXT_CHARS else ""
        return f"URL: {url}\n\n{text[:MAX_TEXT_CHARS]}{cut}"
    raise ToolError("too many redirects")


def web_search(query: str, limit: int = DEFAULT_RESULTS) -> str:
    params = urllib.parse.urlencode({"q": query, "format": "json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{SEARXNG_URL}/search?{params}", timeout=TIMEOUT_S) as resp:
            data = json.load(resp)
    except (OSError, ValueError) as exc:
        raise ToolError(f"search backend unavailable: {exc}") from exc
    results = data.get("results", [])[:limit]
    if not results:
        return f"No results for: {query}"
    blocks = [f"{i}. {html.unescape(r.get('title', ''))}\n   {r.get('url', '')}\n   {r.get('content', '').strip()}"
              for i, r in enumerate(results, 1)]
    return "\n\n".join(blocks)


def _call(name: str, args: dict, search, fetch) -> str:
    if name == "web_search":
        query = str(args.get("query", "")).strip()
        if not query:
            raise ToolError("query is required")
        try:
            limit = int(args.get("max_results") or DEFAULT_RESULTS)
        except (TypeError, ValueError):
            limit = DEFAULT_RESULTS
        return search(query, max(1, min(limit, MAX_RESULTS)))
    if name == "fetch_url":
        return fetch(str(args.get("url", "")).strip())
    raise ToolError(f"unknown tool: {name}")


def _handle(msg: dict, search, fetch) -> dict | None:
    method, msg_id = msg.get("method"), msg.get("id")
    if msg_id is None:  # notifications need no reply
        return None
    params = msg.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION), "capabilities": {"tools": {}},
                  "serverInfo": {"name": "local-ai-websearch", "version": "1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            text, failed = _call(params.get("name", ""), params.get("arguments") or {}, search, fetch), False
        except ToolError as exc:
            text, failed = f"Error: {exc}", True
        result = {"content": [{"type": "text", "text": text}], "isError": failed}
    else:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def serve(inp=sys.stdin, out=sys.stdout, search=web_search, fetch=fetch_url) -> None:
    for line in inp:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = _handle(msg, search, fetch) if isinstance(msg, dict) else None
        if reply is not None:
            out.write(json.dumps(reply, ensure_ascii=False) + "\n")
            out.flush()


if __name__ == "__main__":
    serve()
