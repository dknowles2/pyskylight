"""Shared fixtures, including a fake Skylight API that records requests."""

from collections import deque
from dataclasses import dataclass, field
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer


@dataclass
class _Raw:
    """A response body that is not JSON."""

    text: str
    content_type: str


@dataclass
class RecordedRequest:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: Any


@dataclass
class FakeApi:
    """Records the requests that it receives, and returns the queued responses."""

    url: str = ""
    requests: list[RecordedRequest] = field(default_factory=list)
    responses: deque = field(default_factory=deque)

    def queue(
        self, payload: Any = None, status: int = 200, *, headers: dict[str, str] | None = None
    ) -> None:
        self.responses.append((status, payload, headers))

    def queue_raw(
        self,
        text: str,
        status: int = 200,
        content_type: str = "text/plain",
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Queue a response body that is not JSON."""
        self.responses.append((status, _Raw(text, content_type), headers))

    @property
    def last(self) -> RecordedRequest:
        return self.requests[-1]

    async def _handle(self, request: web.Request) -> web.Response:
        body: Any = None
        if request.can_read_body:
            try:
                body = await request.json()
            except ValueError:
                body = await request.text()
        self.requests.append(
            RecordedRequest(
                method=request.method,
                path=request.path,
                query=dict(request.query),
                headers=dict(request.headers),
                body=body,
            )
        )
        status, payload, headers = self.responses.popleft() if self.responses else (200, {}, None)
        if payload is None:
            return web.Response(status=status, headers=headers)
        if isinstance(payload, _Raw):
            return web.Response(
                text=payload.text, status=status, content_type=payload.content_type, headers=headers
            )
        return web.json_response(payload, status=status, headers=headers)


@pytest.fixture
async def api():
    fake = FakeApi()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", fake._handle)
    server = TestServer(app, host="localhost")
    await server.start_server()
    fake.url = str(server.make_url("")).rstrip("/")
    try:
        yield fake
    finally:
        await server.close()
