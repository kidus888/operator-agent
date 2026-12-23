"""The process tests/e2e_restart.sh kills: one prospect from new to a placed pilot order (tests/flow.py) on the files in
one folder, offline, with the scripted model and the stand-in front door. Started again on the same folder after a
`kill -9`, it carries on from the files.

Usage: .venv/bin/python tests/restart_drive.py WORK [--out unbroken.json] [--check unbroken.json]
`--check` compares what happened with an unbroken run's effects and exits 1 on any duplicate or loss.
With OPAGENT_TEST_PAUSE_AT=<state>:<kind> (and OPAGENT_WORK=WORK) the outbox stops at that state and waits to be killed."""
import argparse
import asyncio
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]        # the test helpers, and the package itself

import uvicorn                                                    # noqa: E402

import scripted_agents                                            # noqa: E402
from flow import drive, problems                                  # noqa: E402
from opagent import llm                                           # noqa: E402
from opagent.services.factory import FactoryChannel, standin_app  # noqa: E402
from wiring import System                                         # noqa: E402

SECRET = "whsec_" + "c2VjcmV0LWZvci10ZXN0cy1vbmx5LTEyMzQ1Ng=="      # a test-only key


def scripted_models() -> llm.Models:
    """Models whose every route answers from tests/scripted_agents.py (as conftest's `fake_models` does)."""
    async def fake(m, system, user, max_tokens, temperature):
        out = scripted_agents.answer(system, user)
        return (out if isinstance(out, str) else json.dumps(out)), {"prompt_tokens": 10, "completion_tokens": 5}, "stop"
    os.environ["STUB_MODEL_KEY"] = "k"
    llm.stream_chat = fake
    cfg = {"providers": {"p": {"base_url": "http://unused", "key_env": "STUB_MODEL_KEY"}},
           "models": {"small": {"provider": "p", "id": "little"}},
           "routes": {"small": {"model": "small"}, "large": {"model": "small"}, "large_fast": {"model": "small"}}}
    return llm.Models(cfg, killed=lambda: False)


def serve(app) -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            return f"http://127.0.0.1:{port}"
        time.sleep(0.05)
    raise SystemExit("the stand-in front door did not start")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("work")
    ap.add_argument("--out")
    ap.add_argument("--check")
    a = ap.parse_args()
    work = Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    s = System(work, scripted_models(), heartbeat=True)
    s.ports.delivery["factory_contract_v1"] = FactoryChannel(serve(standin_app(s.world, SECRET)) + "/mcp", SECRET,
                                                             run_id="restart")
    got = asyncio.run(drive(s))
    if a.out:
        Path(a.out).write_text(json.dumps(got, indent=1))
    if a.check:
        found = problems(got, json.loads(Path(a.check).read_text()))
        for p in found:
            print("PROBLEM", p)
        return 1 if found else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
