"""T6: the Factory client against Week 2's own front door (delivery-harness@e1e8859, harness/frontdoor.py), not a copy.

The front door runs from the Week 2 clone in its own environment, with its work and records in a temporary folder.
With no world in the order, it answers as in Sim Hours' Check contract: accepted, tracked, nothing built. Skipped when
the Week 2 clone is absent (`WEEK2_REPO`, default ~/Projects/trp2-delivery-harness)."""
import asyncio
import os
import socket
import subprocess
import time
from pathlib import Path

import pytest

from opagent.services.factory import FactoryChannel
from opagent.services.ports import NotAllowed

WEEK2 = Path(os.environ.get("WEEK2_REPO", Path.home() / "Projects" / "trp2-delivery-harness"))
SECRET = "whsec_" + "c2VjcmV0LWZvci10ZXN0cy1vbmx5LTEyMzQ1Ng=="        # a test-only key
WRONG = "whsec_" + "d3Jvbmctc2VjcmV0LWZvci10ZXN0cy0xMjM0NQ=="

pytestmark = pytest.mark.skipif(not (WEEK2 / "harness" / "frontdoor.py").exists(), reason="no Week 2 clone")


@pytest.fixture
def week2_front_door(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env.update(HOST="127.0.0.1", PORT=str(port), HARNESS_SECRET=SECRET, HARNESS_WORK=str(tmp_path / "work"),
               HARNESS_RECORDS=str(tmp_path / "records"))
    proc = subprocess.Popen(["uv", "run", "python", "-m", "harness.frontdoor"], cwd=WEEK2, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(120):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.25)
        else:
            pytest.fail("Week 2's front door did not start")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_the_client_meets_week2s_own_front_door(week2_front_door):
    order = {"client_name": "Quillfern Analytics", "request_text": "Refund approvals under the limit go through."}

    async def go():
        ch = FactoryChannel(week2_front_door, SECRET, run_id="contract-test")
        try:
            placed = await ch.place("pilot-quillfern-1", order)
            assert placed["accepted"] and placed["state"] == "queued"
            assert await ch.place("pilot-quillfern-1", order) == placed              # one order, the first answer
            status = await ch.status("pilot-quillfern-1")
            assert status["state"] == "queued" and "nothing to build" in status["note"]
            assert (await ch.status("pilot-nobody-1"))["state"] == "unknown"
        finally:
            await ch.close()
        wrong = FactoryChannel(week2_front_door, WRONG, run_id="contract-test")
        try:
            with pytest.raises(NotAllowed, match="401"):
                await wrong.place("pilot-quillfern-2", order)
        finally:
            await wrong.close()
    asyncio.run(go())
