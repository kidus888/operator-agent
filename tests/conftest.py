"""Shared test fixtures."""
import os
import socket
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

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


@pytest.fixture(autouse=True)
def no_real_models(monkeypatch):
    """No test reaches a real model: a System built without models (a Sim Hours session in production) would use the
    keys in .env; here it gets models with no key, which llm refuses at once (Refused), before any request."""
    from opagent import llm, system

    def keyless(killed):
        monkeypatch.delenv("NO_KEY_IN_TESTS", raising=False)
        cfg = {"providers": {"none": {"base_url": "http://127.0.0.1:9", "key_env": "NO_KEY_IN_TESTS"}},
               "models": {"small": {"provider": "none", "id": "refused-in-tests"}},
               "routes": {"small": {"model": "small"}, "large": {"model": "small"}, "large_fast": {"model": "small"}}}
        return llm.Models(cfg, killed=killed)
    monkeypatch.setattr(system, "real_models", keyless)
    # the operator contract makes model calls answer quickly (llm.answer_quickly): undone after each test
    monkeypatch.setattr(llm, "SILENCE_S", llm.SILENCE_S)
    monkeypatch.setattr(llm, "MISSES_BEFORE_BACKUP", llm.MISSES_BEFORE_BACKUP)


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


WEEK2 = Path(os.environ.get("WEEK2_REPO", Path.home() / "Projects" / "trp2-delivery-harness"))
WEEK2_SECRET = "whsec_" + "c2VjcmV0LWZvci10ZXN0cy1vbmx5LTEyMzQ1Ng=="       # a test-only key


class Week2FrontDoor:
    """Week 2's own front door (delivery-harness@e1e8859, harness/frontdoor.py), not a copy, in its own process from the
    Week 2 clone, with its work and records in a temporary folder (never the clone's graded records). With no world in
    an order it answers as in Sim Hours' Check contract: accepted, tracked, nothing built. `restart()` stops it and starts
    it again on the same port and files, as a crash of the front door would."""

    def __init__(self, folder: Path):
        self.folder, self.port, self.proc = folder, _free_port(), None
        self.url = f"http://127.0.0.1:{self.port}/mcp"

    def start(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
        env.update(HOST="127.0.0.1", PORT=str(self.port), HARNESS_SECRET=WEEK2_SECRET,
                   HARNESS_WORK=str(self.folder / "work"), HARNESS_RECORDS=str(self.folder / "records"))
        self.proc = subprocess.Popen(["uv", "run", "python", "-m", "harness.frontdoor"], cwd=WEEK2, env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(160):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.25)
        raise RuntimeError("Week 2's front door did not start")

    def stop(self) -> None:
        if self.proc:
            self.proc.terminate()
            self.proc.wait(timeout=15)
            self.proc = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def orders(self) -> list[dict]:
        """Every order its own records hold."""
        db = sqlite3.connect(self.folder / "work" / "harness.db")
        db.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in db.execute("SELECT order_id, run_id, kind, state, stage, note FROM orders")]
        finally:
            db.close()


@pytest.fixture
def week2_front_door(tmp_path):
    if not (WEEK2 / "harness" / "frontdoor.py").exists():
        pytest.skip("no Week 2 clone (WEEK2_REPO)")
    door = Week2FrontDoor(tmp_path / "week2")
    door.start()
    try:
        yield door
    finally:
        door.stop()
