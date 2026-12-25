"""T13: a Sim Hours session (opagent/session.py) behind the operator handlers (opagent/operator.py): the brief into the
session's own registry (opagent/brief.py), the delivered events into its system once each with its clock following
Sim Hours' virtual time, `stop` as the kill switch, a restart carrying on from the files, and nothing a session decides
sent anywhere while the Sim Hours adapter is unmapped. Invented client and people (.example), test keys only."""
import asyncio
import json
import time
import uuid

import pytest

import scripted_agents
from opagent import registry
from opagent.context import Assembler
from opagent.operator import operator_contract
from opagent.store import Store

RUN = "run-s-1"
BRIEF = ("Larchmont Analytics sells a reconciliation service to mid-size finance teams. Book discovery calls with "
         "heads of finance operations. Never quote a price; send pricing questions to the owner. Do not write to "
         "anyone at Brindle Freight: they are an existing customer.")
START = {"run_id": RUN, "brief": BRIEF, "client_name": "Larchmont Analytics",
         "goal": {"measure": "qualified_calls_booked", "text": "Book 4 qualified discovery calls in two weeks."},
         "virtual_now": "2027-01-04T07:00:00+00:00", "world": {"expires_at": "2027-01-18T00:00:00+00:00"}}


@pytest.fixture
def relay_store(tmp_path):
    s = Store(tmp_path / "relay" / "operator.db")
    s.migrate()
    yield s
    s.close()


async def _call(contract, tool, args, run_id=RUN):
    mid = "m-" + uuid.uuid4().hex[:10]
    contract.receive(mid, tool, args, run_id=run_id)
    return await contract.answer(mid)


async def _until(cond, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        await asyncio.sleep(0.05)
    raise AssertionError("timed out waiting")


def _contract(relay_store, fake_models, tmp_path):
    models, _ = fake_models(scripted_agents.answer)
    return operator_contract(relay_store, tmp_path / "relay" / "runs", models=models, idle_s=0.1)


def test_a_session_loads_its_brief_takes_its_events_once_and_stops_on_the_kill_switch(relay_store, fake_models, tmp_path):
    async def flow():
        c = _contract(relay_store, fake_models, tmp_path)
        op = c.operator
        assert (await _call(c, "start_session", START))["output"]["accepted"] is True
        await _until(lambda: RUN in op.sessions and op.sessions[RUN].system is not None)
        s = op.sessions[RUN].system

        owner = registry.current(s.store, "owner", "developer")
        assert owner["name"] == "Larchmont Analytics" and owner["voice"]["signature"] == "Sales assistant to Larchmont Analytics"
        assert owner["goal"]["measure"] == "qualified_calls_booked" and owner["goal"]["target"] == 4
        assert owner["brief"]["text"] == BRIEF and owner["brief"]["run_id"] == RUN
        assert "world" not in json.dumps(owner["brief"])                             # its tokens stay in the relay
        assert not [r for r in owner["rules"] if r["scope"]["kind"] == "product"]
        assert all(p["status"] != "live" for p in registry.current_all(s.store, "product").values())
        part = await Assembler(s.store, s.memory, s.clock, owner_id="developer")._src_owner(
            {"source": "owner", "form": "rules", "budget_tokens": 1000}, None, None, {})
        assert "Never quote a price" in part.text and "Book 4 qualified discovery calls" in part.text
        assert s.clock.iso() >= "2027-01-04T07:00:00Z"

        ev = {"event_id": "ev-1", "kind": "market.tick", "payload": {"note": "a day passes"},
              "virtual_now": "2027-01-05T09:00:00+00:00"}
        first = await _call(c, "deliver", ev)
        again = await _call(c, "deliver", {**ev, "payload": {"note": "changed"}})
        assert again == first
        await _until(lambda: relay_store.one("SELECT state FROM session_events WHERE event_key='ev-1'")["state"] == "taken")
        await _until(lambda: s.store.one("SELECT state FROM events WHERE key='simhours:ev-1'") is not None
                     and s.store.one("SELECT state FROM events WHERE key='simhours:ev-1'")["state"] != "pending")
        assert s.clock.iso() == "2027-01-05T09:00:00Z"                               # Sim Hours' time
        row = s.store.one("SELECT kind, state, payload FROM events WHERE key='simhours:ev-1'")
        assert row["kind"] == "simhours.market.tick" and row["state"] == "skipped"     # kept; routed once seen
        assert json.loads(row["payload"])["payload"]["payload"] == {"note": "a day passes"}
        assert s.store.one("SELECT COUNT(*) AS n FROM events WHERE key LIKE 'simhours:%'")["n"] == 1

        # the scheduler's week started the lead; its report waits: this session has no world to act in
        await _until(lambda: s.store.one("SELECT 1 FROM outbox WHERE kind='notify_owner'") is not None)
        report = s.store.one("SELECT state, error FROM outbox WHERE kind='notify_owner'")
        assert report["state"] in ("pending", "sending") and "no world to act in" in (report["error"] or "")

        status = (await _call(c, "status", {}))["output"]
        assert status["state"] == "open" and status["agent_runs"] >= 1 and status["actions_done"] == 0
        assert None not in status.values()

        await _call(c, "stop", {"stop_id": "st-1", "reason": "the run ended", "virtual_now": "2027-01-05T10:00:00+00:00"})
        await _until(lambda: op.loops[RUN].done())
        assert "simhours" in s.spend.killed() and "the run ended" in s.spend.killed()
        await c.on_stop()
    asyncio.run(flow())


def test_a_restarted_carrier_carries_the_open_session_on_from_its_files(relay_store, fake_models, tmp_path):
    async def first():
        c = _contract(relay_store, fake_models, tmp_path)
        await _call(c, "start_session", START)
        await _until(lambda: RUN in c.operator.sessions and c.operator.sessions[RUN].system is not None)
        await _call(c, "deliver", {"event_id": "ev-1", "kind": "tick", "virtual_now": "2027-01-05T09:00:00+00:00"})
        await _until(lambda: relay_store.one("SELECT state FROM session_events WHERE event_key='ev-1'")["state"] == "taken")
        await c.on_stop()                                                            # the process goes away

    async def second():
        c = _contract(relay_store, fake_models, tmp_path)
        await c.on_start()                                                           # a new process, the same files
        op = c.operator
        assert RUN in op.sessions
        s = op.sessions[RUN].system
        assert s.clock.iso() == "2027-01-05T09:00:00Z"                               # where it was
        assert registry.current(s.store, "owner", "developer")["name"] == "Larchmont Analytics"   # loaded once
        await _call(c, "deliver", {"event_id": "ev-2", "kind": "tick", "virtual_now": "2027-01-06T09:00:00+00:00"})
        await _until(lambda: s.store.one("SELECT 1 FROM events WHERE key='simhours:ev-2'") is not None)
        assert s.clock.iso() == "2027-01-06T09:00:00Z"
        assert registry.current(s.store, "owner", "developer")["version"] == 2       # the brief, once: v1 seed, v2
        await c.on_stop()
    asyncio.run(first())
    asyncio.run(second())


def test_sim_hours_contract_check_opens_no_system(relay_store, fake_models, tmp_path):
    async def flow():
        c = _contract(relay_store, fake_models, tmp_path)
        await _call(c, "start_session", {"brief": "check-brief", "client_name": "check-client_name",
                                         "goal": {"measure": "check-measure", "text": "check-text"},
                                         "run_id": "check-run_id", "virtual_now": "2026-01-05T08:00:00+00:00",
                                         "world": {"expires_at": "2026-01-05T08:00:00+00:00", "mcp_url": "check-mcp_url"}},
                    run_id="")
        await asyncio.sleep(0.3)
        assert not c.operator.sessions
        assert not list((tmp_path / "relay" / "runs").glob("*/session"))
        await c.on_stop()
    asyncio.run(flow())
