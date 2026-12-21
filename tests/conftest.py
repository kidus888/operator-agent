"""Shared test fixtures."""
import socket
import threading
import time

import pytest
import uvicorn


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def serve():
    """Run an ASGI app on a free local port in a thread; yields a function app -> base URL."""
    servers = []

    def start(app) -> str:
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started, "test server did not start"
        servers.append(server)
        return f"http://127.0.0.1:{port}"
    yield start
    for s in servers:
        s.should_exit = True


@pytest.fixture
def fake_models(monkeypatch):
    """A function answer -> (Models whose every route is a stub, calls seen). `answer`: a dict (sent as JSON), a string,
    an exception (raised), or a function (system, user) -> one of those. For a model that cannot be asked, raise
    llm.Refused: it ends the call at once, where other errors are retried for minutes."""
    import json

    from opagent import llm

    def make(answer):
        seen = []

        async def fake(m, system, user, max_tokens, temperature):
            seen.append((system, user))
            out = answer(system, user) if callable(answer) else answer
            if isinstance(out, Exception):
                raise out
            text = out if isinstance(out, str) else json.dumps(out)
            return text, {"prompt_tokens": 10, "completion_tokens": 5}, "stop"
        monkeypatch.setenv("STUB_MODEL_KEY", "k")
        monkeypatch.setattr(llm, "stream_chat", fake)
        monkeypatch.setattr(llm, "_DOWN", {})
        cfg = {"providers": {"p": {"base_url": "http://unused", "key_env": "STUB_MODEL_KEY"}},
               "models": {"small": {"provider": "p", "id": "little"}},
               "routes": {"small": {"model": "small"}, "large": {"model": "small"}, "large_fast": {"model": "small"}}}
        return llm.Models(cfg, killed=lambda: False), seen
    return make


class FakeRun:
    """A run that records nothing: for model calls in tests."""
    model, cost_usd, route, max_tokens = "", 0.0, "small", None

    def add(self, *a, **kw):
        pass
