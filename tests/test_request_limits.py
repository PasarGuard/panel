from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app import middlewares
from app.middlewares.request_limits import MaxRequestBodySizeMiddleware


class _EchoApp:
    def __init__(self) -> None:
        self.body = b""
        self.started = False

    async def __call__(self, scope, receive, send) -> None:
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            self.body += message.get("body", b"")
            if not message.get("more_body"):
                break
        self.started = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _scope(headers: list[tuple[bytes, bytes]] | None = None) -> dict:
    return {"type": "http", "method": "POST", "path": "/", "headers": headers or []}


@pytest.mark.asyncio
async def test_body_limit_rejects_oversized_content_length_before_endpoint_runs():
    app = _EchoApp()
    middleware = MaxRequestBodySizeMiddleware(app, max_body_size=1024)
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"x" * 4096, "more_body": False}

    async def send(message):
        sent.append(message)

    await middleware(_scope([(b"content-length", b"4096")]), receive, send)

    assert app.started is False
    assert app.body == b""
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413


@pytest.mark.asyncio
async def test_body_limit_rejects_streamed_overflow_without_content_length():
    app = _EchoApp()
    middleware = MaxRequestBodySizeMiddleware(app, max_body_size=8)
    sent: list[dict] = []
    chunks = [
        {"type": "http.request", "body": b"12345", "more_body": True},
        {"type": "http.request", "body": b"67890", "more_body": True},
        {"type": "http.request", "body": b"", "more_body": False},
    ]

    async def receive():
        return chunks.pop(0)

    async def send(message):
        sent.append(message)

    await middleware(_scope(), receive, send)

    assert app.started is False
    assert any(message["type"] == "http.response.start" and message["status"] == 413 for message in sent)


@pytest.mark.asyncio
async def test_body_limit_allows_small_request():
    app = _EchoApp()
    middleware = MaxRequestBodySizeMiddleware(app, max_body_size=1024)
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    await middleware(_scope([(b"content-length", b"2")]), receive, send)

    assert app.started is True
    assert sent[0]["status"] == 200


class _FastApiLikeApp:
    """Mimics FastAPI: a failed body read becomes a 400 response inside the app."""

    async def __call__(self, scope, receive, send) -> None:
        try:
            while True:
                message = await receive()
                if message["type"] != "http.request" or not message.get("more_body"):
                    break
        except Exception:
            await send(
                {"type": "http.response.start", "status": 400, "headers": [(b"content-type", b"application/json")]}
            )
            await send({"type": "http.response.body", "body": b'{"detail":"There was an error parsing the body"}'})
            return
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


@pytest.mark.asyncio
async def test_streamed_overflow_is_reported_as_413_even_when_the_app_answers_400():
    middleware = MaxRequestBodySizeMiddleware(_FastApiLikeApp(), max_body_size=8)
    sent: list[dict] = []
    chunks = [
        {"type": "http.request", "body": b"12345", "more_body": True},
        {"type": "http.request", "body": b"67890", "more_body": True},
    ]

    async def receive():
        return chunks.pop(0)

    async def send(message):
        sent.append(message)

    await middleware(_scope(), receive, send)

    assert sent[0]["status"] == 413
    assert b"Request body too large" in sent[1]["body"]


def _app_with_body_limit(monkeypatch, limit: int) -> TestClient:
    monkeypatch.setattr(middlewares.server_settings, "max_request_body_size", limit)
    app = FastAPI()
    middlewares.setup_middleware(app)

    @app.post("/echo")
    async def echo(request: Request):
        return {"size": len(await request.body())}

    return TestClient(app)


def test_setup_middleware_applies_the_configured_body_limit(monkeypatch):
    client = _app_with_body_limit(monkeypatch, 16)

    assert client.post("/echo", content=b"x" * 16).json() == {"size": 16}
    response = client.post("/echo", content=b"x" * 17)
    assert response.status_code == 413
    assert response.json() == {"detail": "Request body too large"}


def test_zero_body_limit_disables_the_check(monkeypatch):
    client = _app_with_body_limit(monkeypatch, 0)

    assert client.post("/echo", content=b"x" * 4096).json() == {"size": 4096}


def test_refused_requests_are_in_the_access_log(monkeypatch):
    lines = []
    monkeypatch.setattr(
        middlewares, "get_logger", lambda _: SimpleNamespace(info=lambda *args, **_: lines.append(args))
    )
    client = _app_with_body_limit(monkeypatch, 16)

    assert client.post("/echo", content=b"x" * 17).status_code == 413

    assert any("413" in " ".join(map(str, line)) for line in lines)


@pytest.mark.parametrize("chunked", [False, True])
def test_refused_requests_keep_the_cors_headers(monkeypatch, chunked):
    """Without them the browser reports a network error instead of the reason."""
    monkeypatch.setattr(middlewares.cors_settings, "allowed_origins", ["https://panel.example.com"])
    client = _app_with_body_limit(monkeypatch, 16)
    body = (b"x" * 10 for _ in range(2)) if chunked else b"x" * 17

    response = client.post("/echo", content=body, headers={"origin": "https://panel.example.com"})

    assert response.status_code == 413
    assert response.headers["access-control-allow-origin"] == "https://panel.example.com"
