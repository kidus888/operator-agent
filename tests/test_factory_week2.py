"""T6: the Factory client against Week 2's own front door (delivery-harness@e1e8859, harness/frontdoor.py), not a copy.

The front door runs from the Week 2 clone in its own environment, with its work and records in a temporary folder.
With no world in the order, it answers as in Sim Hours' Check contract: accepted, tracked, nothing built. Skipped when
the Week 2 clone is absent (`WEEK2_REPO`, default ~/Projects/trp2-delivery-harness). The front door's fixture is
in tests/conftest.py."""
import asyncio

import pytest

from conftest import WEEK2_SECRET
from opagent.services.factory import FactoryChannel
from opagent.services.ports import NotAllowed

SECRET, WRONG = WEEK2_SECRET, "whsec_" + "d3Jvbmctc2VjcmV0LWZvci10ZXN0cy0xMjM0NQ=="


def test_the_client_meets_week2s_own_front_door(week2_front_door):
    order = {"client_name": "Quillfern Analytics", "request_text": "Refund approvals under the limit go through."}

    async def go():
        ch = FactoryChannel(week2_front_door.url, SECRET, run_id="contract-test")
        try:
            placed = await ch.place("pilot-quillfern-1", order)
            assert placed["accepted"] and placed["state"] == "queued"
            assert await ch.place("pilot-quillfern-1", order) == placed              # one order, the first answer
            status = await ch.status("pilot-quillfern-1")
            assert status["state"] == "queued" and "nothing to build" in status["note"]
            assert (await ch.status("pilot-nobody-1"))["state"] == "unknown"
        finally:
            await ch.close()
        wrong = FactoryChannel(week2_front_door.url, WRONG, run_id="contract-test")
        try:
            with pytest.raises(NotAllowed, match="401"):
                await wrong.place("pilot-quillfern-2", order)
        finally:
            await wrong.close()
    asyncio.run(go())
