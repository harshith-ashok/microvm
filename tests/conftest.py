"""Test fixtures.

The tests call the FastAPI app *in-process* through a tiny ASGI client (no network,
no extra packages), so 1,000 concurrent requests cost almost nothing to set up.
Each test gets a fresh database and a fresh fake driver.
"""
import asyncio
import json
import os
from dataclasses import dataclass

import pytest

os.environ.setdefault("MICROVM_DB", ":memory:")  # importing main must not create a file

import main  # noqa: E402
from store import Store  # noqa: E402


class Response:
    def __init__(self, status_code: int, body: bytes, headers: dict | None = None) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    def json(self):
        return json.loads(self._body)

    @property
    def text(self) -> str:
        return self._body.decode()


class ASGIClient:
    def __init__(self, app) -> None:
        self.app = app

    async def request(self, method: str, url: str, body=None, key: str | None = None) -> Response:
        path, _, query = url.partition("?")
        payload = b"" if body is None else json.dumps(body).encode()
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
        if key is not None:
            headers.append((b"idempotency-key", key.encode()))
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
            "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
            "headers": headers, "client": ("test", 0), "server": ("test", 80),
        }
        sent_body, done = False, asyncio.Event()
        status, chunks, resp_headers = 0, [], {}

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                resp_headers.update({k.decode(): v.decode() for k, v in message.get("headers", [])})
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if not message.get("more_body"):
                    done.set()

        await self.app(scope, receive, send)
        return Response(status, b"".join(chunks), resp_headers)

    async def post(self, url: str, body=None, key: str | None = None) -> Response:
        return await self.request("POST", url, body, key)

    async def get(self, url: str) -> Response:
        return await self.request("GET", url)

    async def delete(self, url: str) -> Response:
        return await self.request("DELETE", url)


@dataclass
class Env:
    client: ASGIClient
    store: Store
    driver: "main.FakeDriver"
    db_path: str


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def env(monkeypatch, tmp_path) -> Env:
    db_path = str(tmp_path / "test.db")
    store = Store(db_path)
    driver = main.FakeDriver()
    driver.latency = 0.01
    driver.fail_rate = 0.0
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "driver", driver)
    monkeypatch.setattr(main, "BOOTS", {})
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 2.0)
    monkeypatch.setattr(main, "MAX_LIVE", 10_000)      # capacity tests lower this
    monkeypatch.setattr(main, "STOPS", {})
    return Env(client=ASGIClient(main.app), store=store, driver=driver, db_path=db_path)