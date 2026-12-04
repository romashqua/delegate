"""gpu/websearch_mcp.py: MCP stdio server with web_search (SearXNG) and fetch_url for llama-server's chat."""
import importlib.util
import io
import json
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "gpu" / "websearch_mcp.py"


@pytest.fixture(scope="module")
def mcp():
    spec = importlib.util.spec_from_file_location("websearch_mcp", SRC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _serve(mcp, messages, **handlers):
    out = io.StringIO()
    mcp.serve(io.StringIO("".join(json.dumps(m) + "\n" for m in messages)), out, **handlers)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_initialize_lists_tools_and_ignores_notifications(mcp):
    replies = _serve(mcp, [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ])

    assert [r["id"] for r in replies] == [1, 2]
    assert replies[0]["result"]["capabilities"] == {"tools": {}}
    assert {t["name"] for t in replies[1]["result"]["tools"]} == {"web_search", "fetch_url"}


def test_tools_call_returns_text_content(mcp):
    replies = _serve(mcp, [
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "web_search", "arguments": {"query": "q"}}},
    ], search=lambda query, limit: f"found {query} x{limit}")

    assert replies[0]["result"] == {"content": [{"type": "text", "text": "found q x5"}], "isError": False}


def test_tool_errors_are_reported_not_raised(mcp):
    def boom(url):
        raise mcp.ToolError("blocked address")

    replies = _serve(mcp, [
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "fetch_url", "arguments": {"url": "http://x"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 6, "method": "bogus/method"},
    ], fetch=boom)

    assert replies[0]["result"]["isError"] is True and "blocked" in replies[0]["result"]["content"][0]["text"]
    assert replies[1]["result"]["isError"] is True
    assert replies[2]["error"]["code"] == -32601


@pytest.mark.parametrize("addr", ["127.0.0.1", "10.5.0.20", "192.168.1.1", "172.16.0.1", "169.254.169.254",
                                  "100.64.0.1", "0.0.0.0", "::1", "fd00::1", "fe80::1", "::ffff:10.0.0.1"])
def test_private_and_special_addresses_are_refused(mcp, addr):
    assert mcp.is_public_ip(addr) is False


@pytest.mark.parametrize("addr", ["8.8.8.8", "140.82.112.3", "2606:4700:4700::1111"])
def test_public_addresses_are_allowed(mcp, addr):
    assert mcp.is_public_ip(addr) is True


def test_resolve_refuses_host_with_any_private_address(mcp, monkeypatch):
    monkeypatch.setattr(mcp.socket, "getaddrinfo", lambda *a, **k: [
        (mcp.socket.AF_INET, None, None, "", ("93.184.216.34", 0)),
        (mcp.socket.AF_INET, None, None, "", ("10.0.0.5", 0)),
    ])

    with pytest.raises(mcp.ToolError, match="internal"):
        mcp.resolve_public("rebind.example", 443)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/x", "gopher://x", "http://", "javascript:1"])
def test_only_http_urls_with_host(mcp, url):
    with pytest.raises(mcp.ToolError):
        mcp.fetch_url(url)


def test_html_is_reduced_to_text(mcp):
    html = "<html><head><title>T</title><style>p{}</style><script>evil()</script></head>" \
           "<body><h1>Head</h1><p>Body &amp; text</p></body></html>"

    text = mcp.html_to_text(html)

    assert "evil" not in text and "p{}" not in text
    assert "Head" in text and "Body & text" in text
