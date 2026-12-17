# /data/zh/SandboxHub/tests/unit/test_forwarder.py
"""
forwarder 单元测试

验证每次转发独立创建/关闭 client（不复用常驻连接池）以及结构化错误响应。
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import src.proxy.forwarder as forwarder_module
from src.proxy.forwarder import close_all_clients, close_client


@pytest.mark.asyncio
async def test_close_client_is_noop():
    # 转发不再持有常驻连接池；保留函数仅为兼容调用方，不应抛异常
    await close_client("172.17.0.5")
    await close_client("1.2.3.4")


@pytest.mark.asyncio
async def test_close_all_clients_is_noop():
    await close_all_clients()


@pytest.mark.asyncio
async def test_forward_creates_and_closes_client_per_request():
    """每次转发独立建 client 并关闭：容器重建/IP 复用后不会命中旧连接。"""
    from src.proxy.forwarder import forward

    clients = []

    def fake_get_client(_ip):
        c = AsyncMock()
        c.request = AsyncMock(return_value=httpx.Response(200, json={"success": True}))
        clients.append(c)
        return c

    req = _fake_request()
    with patch.object(forwarder_module, "_get_client", side_effect=fake_get_client) as get_client:
        r1 = await forward("172.17.0.9", "api/terminal/execute", req)
        r2 = await forward("172.17.0.9", "api/terminal/execute", req)
    assert r1.status_code == 200 and r2.status_code == 200
    assert get_client.call_count == 2
    assert len(clients) == 2 and clients[0] is not clients[1]
    clients[0].aclose.assert_awaited_once()
    clients[1].aclose.assert_awaited_once()


# ── 结构化错误响应（issue #4）─────────────────────────────────────────────────


def _fake_request() -> MagicMock:
    req = MagicMock()
    req.body = AsyncMock(return_value=b"")
    req.headers = {}
    req.method = "POST"
    req.query_params = {}
    return req


async def _forward_with_error(exc: Exception):
    from src.proxy.forwarder import forward

    client = AsyncMock()
    client.request = AsyncMock(side_effect=exc)
    with patch.object(forwarder_module, "_get_client", return_value=client):
        resp = await forward("172.17.0.9", "api/terminal/execute", _fake_request())
    client.aclose.assert_awaited_once()
    return resp


@pytest.mark.asyncio
async def test_connect_error_returns_structured_502():
    resp = await _forward_with_error(httpx.ConnectError("[Errno 2] No such file or directory"))
    assert resp.status_code == 502
    body = json.loads(resp.body)
    assert body["reason"] == "upstream_unreachable"
    assert body["error"].startswith("proxy error:")
    assert "acquire" in body["detail"]


@pytest.mark.asyncio
async def test_read_timeout_returns_structured_504():
    resp = await _forward_with_error(httpx.ReadTimeout("timed out"))
    assert resp.status_code == 504
    body = json.loads(resp.body)
    assert body["reason"] == "upstream_timeout"


@pytest.mark.asyncio
async def test_unknown_error_returns_structured_502():
    # 错误信息含引号等特殊字符时，body 仍须是合法 JSON（json.dumps 转义）
    resp = await _forward_with_error(RuntimeError('boom "quoted" \\ path'))
    assert resp.status_code == 502
    body = json.loads(resp.body)
    assert body["reason"] == "proxy_error"
    assert '"quoted"' in body["error"]


@pytest.mark.asyncio
async def test_request_body_is_forwarded_as_stream_without_buffering():
    from src.proxy.forwarder import forward

    chunks = [b"first", b"second"]
    req = _fake_request()
    req.body.side_effect = AssertionError("must not buffer request.body")

    async def stream():
        for chunk in chunks:
            yield chunk

    req.stream = stream
    sent = []

    async def request(**kwargs):
        async for chunk in kwargs["content"]:
            sent.append(chunk)
        return httpx.Response(200, json={"success": True})

    client = AsyncMock()
    client.request.side_effect = request
    with patch.object(forwarder_module, "_get_client", return_value=client):
        response = await forward("172.17.0.9", "api/file/upload", req)
    assert response.status_code == 200 and sent == chunks
    req.body.assert_not_called()
    client.aclose.assert_awaited_once()
