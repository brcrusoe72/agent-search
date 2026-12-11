"""Offline contract tests for the opt-in You.com free MCP provider.

No test contacts the network: every request goes through httpx.MockTransport.
"""
import asyncio
import json

import httpx
import pytest

from app import main
from app.search_providers import PROVIDERS, YOUCOM_MCP_URL, YoucomProvider
from tests.test_api import isolated_app_state  # noqa: F401


def _payload(n=3):
    web = [
        {
            "url": f"https://example.com/{i}",
            "title": f"Result {i}",
            "description": f"Snippet {i}",
            "contents": {"highlights": [f"highlight {i}"]},
        }
        for i in range(n)
    ]
    return {"results": {"web": web}}


def _sse(payload, rpc_id=1):
    note = {"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "ok"}}
    result = {"jsonrpc": "2.0", "id": rpc_id, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
    return f"event: message\ndata: {json.dumps(note)}\n\nevent: message\ndata: {json.dumps(result)}\n\n"


def _run(handler, query="free web search", count=5):
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
            return await YoucomProvider().search(client, query, count)

    return asyncio.run(go()), seen


def test_free_mcp_request_contract():
    response, seen = _run(lambda r: httpx.Response(200, text=_sse(_payload())), count=5)

    assert response.upstream_status == "ok"
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert str(request.url) == YOUCOM_MCP_URL == "https://api.you.com/mcp/free"
    body = json.loads(request.content)
    assert body["jsonrpc"] == "2.0"
    assert body["method"] == "tools/call"
    assert body["params"] == {"name": "you-search", "arguments": {"query": "free web search", "count": 5}}
    assert "text/event-stream" in request.headers["accept"]
    assert "youdotcom-integration/brcrusoe72-agent-search" in request.headers["user-agent"]
    assert "authorization" not in request.headers
    assert "x-api-key" not in request.headers


def test_parses_event_stream_with_notification_first():
    response, _ = _run(lambda r: httpx.Response(200, text=_sse(_payload(2))))

    assert [r["url"] for r in response.results] == ["https://example.com/0", "https://example.com/1"]
    first = response.results[0]
    assert first["title"] == "Result 0"
    assert first["content"] == "Snippet 0"
    assert first["engines"] == ["youcom"]


def test_parses_plain_json_response():
    body = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps(_payload(1))}]}}
    response, _ = _run(lambda r: httpx.Response(200, json=body))

    assert response.upstream_status == "ok"
    assert len(response.results) == 1


def test_requested_result_bound_is_sent_and_enforced():
    # The server ignores the bound here and returns 10 rows; the provider still caps at the request.
    response, seen = _run(lambda r: httpx.Response(200, text=_sse(_payload(10))), count=3)

    assert json.loads(seen[0].content)["params"]["arguments"]["count"] == 3
    assert len(response.results) == 3


@pytest.mark.parametrize("requested, sent", [(0, 1), (500, 50)])
def test_bound_is_clamped(requested, sent):
    _, seen = _run(lambda r: httpx.Response(200, text=_sse(_payload(1))), count=requested)

    assert json.loads(seen[0].content)["params"]["arguments"]["count"] == sent


@pytest.mark.parametrize("status", [401, 402, 403, 429, 500])
def test_denied_or_limited_response_is_an_error_without_rest_fallback(status):
    response, seen = _run(lambda r: httpx.Response(status, json={"error": "denied"}))

    assert response.upstream_status == "error"
    assert response.results == []
    assert response.unresponsive_engines == ["youcom"]
    assert response.upstream_errors and "youcom" in response.upstream_errors[0]
    # One request to the free MCP endpoint, and nothing else (no paid REST route).
    assert [str(r.url) for r in seen] == [YOUCOM_MCP_URL]


def test_rate_limit_message_is_specific():
    response, _ = _run(lambda r: httpx.Response(429))

    assert "rate limit" in response.upstream_errors[0]
    assert "no paid fallback" in response.upstream_errors[0]


def test_jsonrpc_error_and_tool_error_are_reported():
    error = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "quota exceeded"}}
    response, _ = _run(lambda r: httpx.Response(200, json=error))
    assert response.upstream_status == "error"
    assert "quota exceeded" in response.upstream_errors[0]

    tool_error = {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": [{"type": "text", "text": "rate limited"}]}}
    response, _ = _run(lambda r: httpx.Response(200, json=tool_error))
    assert response.upstream_status == "error"
    assert "rate limited" in response.upstream_errors[0]


@pytest.mark.parametrize("body", ["not json", "event: message\ndata: nope\n\n", json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "[]"}]}})])
def test_malformed_response_is_an_error(body):
    response, seen = _run(lambda r: httpx.Response(200, text=body))

    assert response.upstream_status == "error"
    assert response.results == []
    assert len(seen) == 1


def test_timeout_is_an_error_without_retry_elsewhere():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    response, seen = _run(handler)

    assert response.upstream_status == "error"
    assert [str(r.url) for r in seen] == [YOUCOM_MCP_URL]


def test_youcom_is_opt_in_only():
    selecting = [mode for mode, packs in main.SEARCH_STRATEGY_MODES.items() if any(p.provider == "youcom" for p in packs)]

    assert selecting == ["youcom"]
    assert [p.provider for p in main.SEARCH_STRATEGY_MODES["youcom"]] == ["youcom"]
    assert "youcom" in PROVIDERS


def test_strategy_mode_youcom_uses_only_the_free_mcp_endpoint(monkeypatch, isolated_app_state):  # noqa: F811
    seen = []

    def handle(request):
        seen.append(str(request.url))
        return httpx.Response(200, text=_sse(_payload(3)))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as upstream:
            monkeypatch.setattr(main, "http_client", upstream)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
                base_url="http://testserver",
            ) as client:
                return await client.get("/search/strategy", params={"q": "free web search", "mode": "youcom", "count": 3})

    response = asyncio.run(run())

    assert response.status_code == 200, response.text
    assert [r["url"] for r in response.json()["results"]][:1] == ["https://example.com/0"]
    assert set(seen) == {YOUCOM_MCP_URL}


class _ChunkedBody(httpx.AsyncByteStream):
    """Yields a body in fixed-size chunks and records how many were pulled."""

    def __init__(self, body: bytes, chunk_size: int = 64 * 1024):
        self.chunks = [body[i:i + chunk_size] for i in range(0, len(body), chunk_size)]
        self.pulled = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.pulled += 1
            yield chunk

    async def aclose(self):
        self.closed = True


def _padded_sse(total_bytes):
    """An event-stream body padded with an SSE comment line to exactly total_bytes."""
    base = _sse(_payload(2)).encode()
    pad = total_bytes - len(base)
    assert pad >= 2
    return base + b":" + b"x" * (pad - 2) + b"\n"


def _run_chunked(body: bytes, headers=None):
    stream = _ChunkedBody(body)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream", **(headers or {})}, stream=stream)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await YoucomProvider().search(client, "free web search", 5)

    return asyncio.run(go()), seen, stream


def test_chunked_response_just_under_size_cap_passes():
    from app.search_providers import YOUCOM_MAX_BYTES

    body = _padded_sse(YOUCOM_MAX_BYTES)
    assert len(body) == YOUCOM_MAX_BYTES
    response, seen, stream = _run_chunked(body)

    assert response.upstream_status == "ok", response.upstream_errors
    assert [r["url"] for r in response.results] == ["https://example.com/0", "https://example.com/1"]
    assert stream.pulled == len(stream.chunks)
    assert [str(r.url) for r in seen] == [YOUCOM_MCP_URL]


def test_chunked_response_just_over_size_cap_fails_cleanly_and_stops_reading():
    from app.search_providers import YOUCOM_MAX_BYTES

    # One byte over the cap, followed by more chunks that must never be read.
    body = _padded_sse(YOUCOM_MAX_BYTES + 1) + b":" + b"y" * (256 * 1024)
    response, seen, stream = _run_chunked(body)

    assert response.upstream_status == "error"
    assert response.results == []
    assert "size limit" in response.upstream_errors[0]
    assert stream.pulled < len(stream.chunks)
    assert stream.closed
    assert [str(r.url) for r in seen] == [YOUCOM_MCP_URL]


def test_declared_content_length_over_size_cap_is_rejected_before_reading():
    from app.search_providers import YOUCOM_MAX_BYTES

    response, seen, stream = _run_chunked(_sse(_payload(1)).encode(), headers={"content-length": str(YOUCOM_MAX_BYTES + 1)})

    assert response.upstream_status == "error"
    assert "size limit" in response.upstream_errors[0]
    assert stream.pulled == 0
    assert [str(r.url) for r in seen] == [YOUCOM_MCP_URL]
