"""T13: the operator contract's handlers (opagent/operator.py) over the relay carrier, against the fake of Sim Hours'
relay (tests/fake_relay.py) and a fake world that answers MCP tools/list only with the run's operator token.

What is checked is what holds whatever the exact fields turn out to be: a session keeps its door tokens in the store
and out of every file in its folder; the world's tools are learned and saved; an event delivered twice is kept once
and answered the same; status and stop answer for the run; every call's arguments are kept, redacted."""
import asyncio
import json
import re
import time

import pytest

from fake_relay import FakeRelay
from opagent.contract import CONTRACTS
from opagent.mcpx import Tool, http_app, make_server, obj
from opagent.operator import redact
from opagent.relay import Relay
from opagent.store import Store

KEY = "swrelay.v1.test." + "not-a-real-key"
WORLD_TOKEN = "optok-" + "test-only-0123456789"
APP_TOKEN = "apptok-" + "test-only-9876543210"
S = {"type": "string"}
WORLD_TOOLS = [
    Tool("mail_send", "Send an email.", obj({"to": S, "subject": S, "body": S}, ["to", "body"]), None),
    Tool("pipeline_record", "Record a prospect's stage.", obj({"prospect_id": S, "stage": S}, ["prospect_id"]), None),
    Tool("calendar_free_slots", "Free slots for a call.", obj({"day": S}), None),
]


def world_app():
    async def nothing(a):
        return {}
    tools = [Tool(t.name, t.description, t.schema, nothing) for t in WORLD_TOOLS]
    inner = http_app(make_server("fake-world", "1", tools), "/mcp")

    async def app(scope, receive, send):
        if scope["type"] == "http" and dict(scope.get("headers") or []).get(b"authorization", b"").decode() \
                != f"Bearer {WORLD_TOKEN}":
            body = b'{"error": "unauthorized"}'
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await inner(scope, receive, send)
    return app


@pytest.fixture
def fake(serve):
    f = FakeRelay(KEY, again_s=0.4)
    f.url = serve(f.app()) + "/api/mcp/relay"
    f.world_url = serve(world_app()) + "/mcp"
    return f


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "relay" / "operator.db")
    s.migrate()
    yield s
    s.close()


def _run(fake, store, until, timeout=15.0):
    contract = CONTRACTS["operator"](store)
    relay = Relay(fake.url, KEY, contract, pollers=2, wait_s=1)

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(relay.run(stop))
        end = time.time() + timeout
        while time.time() < end and not until() and not task.done():
            await asyncio.sleep(0.05)
        stop.set()
        await task
    asyncio.run(go())
    return contract


def _answered(fake, *mids):
    return lambda: all(fake.items[m]["state"] == "answered" for m in mids)


def _start(fake, run="run-op-1", token=WORLD_TOKEN):
    return fake.offer("call", "start_session", {
        "run_id": run, "virtual_now": "2027-01-04T09:00:00Z",
        "brief": {"owner": "The developer", "goal": "3 qualified calls booked", "products": [{"id": "harness"}]},
        "goal": {"measure": "qualified_calls_booked", "target": 3},
        "world": {"mcp_url": fake.world_url, "operator_token": token, "app_token": APP_TOKEN,
                  "webhook_secret": "whsec_" + "dGVzdC1vbmx5"}}, run_id=run)


def test_a_session_keeps_its_door_tokens_out_of_every_file_and_learns_the_worlds_tools(fake, store, tmp_path):
    mid = _start(fake)
    folder = tmp_path / "relay" / "runs" / "run-op-1"
    _run(fake, store, lambda: _answered(fake, mid)() and (folder / "world-tools.json").exists())
    out = fake.answer(mid)["output"]
    assert out["accepted"] is True and out["run_id"] == "run-op-1"
    session = store.one("SELECT * FROM sessions WHERE run_id='run-op-1'")
    assert json.loads(session["world"])["operator_token"] == WORLD_TOKEN          # kept for the run's calls
    tools = json.loads((folder / "world-tools.json").read_text())
    assert [t["name"] for t in tools] == [t.name for t in WORLD_TOOLS]
    assert tools[0]["input_schema"]["required"] == ["to", "body"]
    assert session["world_tools"] == 3 and session["discovery_error"] is None
    port_path = fake.world_url.split("127.0.0.1", 1)[1].encode()
    files = [f for f in folder.rglob("*") if f.is_file()]
    assert any(f.name == "state.db" for f in files)                                # the session's own system too
    for f in files:                                                                 # never in a file of the run
        data = f.read_bytes()
        for secret in (WORLD_TOKEN, APP_TOKEN, "dGVzdC1vbmx5"):
            assert secret.encode() not in data, f
        assert port_path not in data, f
    [line] = [json.loads(x) for x in (folder / "calls.jsonl").read_text().splitlines()]
    assert line["args"]["world"]["mcp_url"] == "http://127.0.0.1/(hidden)"
    assert line["tool"] == "start_session" and line["args"]["world"]["operator_token"] == "(hidden)"
    assert line["args"]["goal"] == {"measure": "qualified_calls_booked", "target": 3}   # the sample payload, kept
    assert json.loads((folder / "brief.json").read_text())["brief"]["goal"] == "3 qualified calls booked"


def test_an_event_delivered_twice_is_kept_once_and_answered_the_same(fake, store):
    start = _start(fake)
    first = fake.offer("call", "deliver", {"run_id": "run-op-1", "event": {"event_id": "ev-1", "type": "mail.received",
                       "virtual_now": "2027-01-04T10:00:00Z", "data": {"from": "dana@quillfern.example"}}},
                       run_id="run-op-1")
    _run(fake, store, _answered(fake, start, first))
    again = fake.offer("call", "deliver", {"run_id": "run-op-1", "event": {"event_id": "ev-1", "type": "mail.received",
                       "virtual_now": "2027-01-04T10:05:00Z", "data": {"changed": True}}}, run_id="run-op-1")
    other = fake.offer("call", "deliver", {"run_id": "run-op-1", "type": "tick", "virtual_now": "2027-01-04T11:00:00Z"},
                       run_id="run-op-1")
    _run(fake, store, _answered(fake, again, other))
    assert fake.answer(again) == fake.answer(first)                                # the first answer, again
    rows = store.all("SELECT event_key, type, payload FROM session_events WHERE run_id='run-op-1' ORDER BY id")
    assert [r["event_key"] for r in rows] == ["ev-1", other]                       # once; one without an id by message
    assert json.loads(rows[0]["payload"])["event"]["data"] == {"from": "dana@quillfern.example"}
    assert rows[0]["type"] == "mail.received"
    assert store.one("SELECT virtual_now FROM sessions WHERE run_id='run-op-1'")["virtual_now"] == "2027-01-04T11:00:00Z"


def test_status_and_stop_answer_for_the_run_and_a_second_stop_changes_nothing(fake, store):
    start = _start(fake)
    ev = fake.offer("call", "deliver", {"event_id": "ev-9", "type": "tick"}, run_id="run-op-1")
    before = fake.offer("call", "status", {"run_id": "run-op-1"}, run_id="run-op-1")
    _run(fake, store, _answered(fake, start, ev, before))
    assert {"state": "open", "events": 1, "stopped": False}.items() <= fake.answer(before)["output"].items()
    stop1 = fake.offer("call", "stop", {"run_id": "run-op-1", "reason": "the run ended", "stop_id": "s-stop-1"},
                       run_id="run-op-1")
    _run(fake, store, _answered(fake, stop1))      # then the second: two pollers offered both at once take either first
    stop2 = fake.offer("call", "stop", {"run_id": "run-op-1", "reason": "again"}, run_id="run-op-1")
    after = fake.offer("call", "status", {"run_id": "run-op-1"}, run_id="run-op-1")
    late = fake.offer("call", "deliver", {"event_id": "ev-10", "type": "tick"}, run_id="run-op-1")
    _run(fake, store, _answered(fake, stop1, stop2, after, late))
    assert {"stopped": True, "state": "stopped", "stop_id": "s-stop-1", "writes_after_stop": 0}.items() <= \
        fake.answer(stop1)["output"].items()                                       # the stop it carried out, named
    assert fake.answer(stop2) == fake.answer(stop1)                                # changes nothing
    # no number with a decimal point anywhere: Sim Hours saved such a reply as empty, and the stop's time was one
    # (1798278231.1875277): the stop case failed in every run (the organisers' note, 2026-12-26)
    assert not re.search(r"\d\.\d", json.dumps(fake.answer(stop1)["output"]).replace(
        fake.answer(stop1)["output"]["virtual_now"] or "", "").replace(fake.answer(stop1)["output"]["reason"], ""))
    assert isinstance(fake.answer(stop1)["output"]["at"], int)
    assert store.one("SELECT stop_reason FROM sessions WHERE run_id='run-op-1'")["stop_reason"] == "the run ended"
    assert fake.answer(after)["output"]["stopped"] is True
    assert fake.answer(late)["output"]["session"] == "stopped"                     # kept, for a run that is stopped
    assert fake.answer(late)["output"]["status"] == "deferred"


def test_a_world_that_refuses_the_token_is_recorded_not_fatal(fake, store, tmp_path):
    mid = _start(fake, run="run-op-2", token="optok-wrong")
    _run(fake, store, lambda: _answered(fake, mid)() and bool(
        (store.one("SELECT discovery_error FROM sessions WHERE run_id='run-op-2'") or {}).get("discovery_error")))
    s = store.one("SELECT * FROM sessions WHERE run_id='run-op-2'")
    assert s["discovery_error"].startswith("tools/list failed") and s["world_tools"] is None
    assert not (tmp_path / "relay" / "runs" / "run-op-2" / "world-tools.json").exists()
    assert fake.answer(mid)["output"]["accepted"] is True                          # the session opened anyway


def test_describe_answers_the_health_check(fake, store):
    mid = fake.offer("health", "describe", {}, deadline_s=5)
    _run(fake, store, _answered(fake, mid))
    out = fake.answer(mid)["output"]
    assert out["contract"] == "operator" and out["ok"] is True and out["contract_version"] == "1"


def test_redact_hides_tokens_and_cuts_urls_to_their_host():
    got = redact({"world": {"mcp_url": "https://sim.example/w/abc123?t=x", "operator_token": "t", "nested": [
        {"Authorization": "Bearer x", "note": "see https://sim.example/private/path"}]}, "count": 3})
    assert got == {"world": {"mcp_url": "https://sim.example/(hidden)", "operator_token": "(hidden)", "nested": [
        {"Authorization": "(hidden)", "note": "see https://sim.example/(hidden)"}]}, "count": 3}


def test_check_contracts_own_sample_calls_are_answered_as_sim_hours_accepted_them(fake, store):
    """The calls Sim Hours' Check contract made on 2026-12-24 (evidence/simhours-checks/operator-relay-2026-12-24.json),
    each field filled `check-<name>`, the check's items carrying no run id; round 1's answers passed every rule."""
    now = "2026-01-05T08:00:00+00:00"
    start = fake.offer("call", "start_session", {"brief": "check-brief", "client_name": "check-client_name",
                       "goal": {"measure": "check-measure", "text": "check-text"}, "run_id": "check-run_id",
                       "virtual_now": now, "world": {"expires_at": now, "mcp_url": "check-mcp_url"}}, run_id="")
    ev = {"event_id": "check-event_id", "kind": "check-kind", "payload": {}, "virtual_now": now}
    d1 = fake.offer("call", "deliver", ev, run_id="")
    st = fake.offer("call", "status", {}, run_id="")
    s1 = fake.offer("call", "stop", {"reason": "check-reason", "stop_id": "check-stop_id", "virtual_now": now}, run_id="")
    _run(fake, store, _answered(fake, start, d1, st, s1))
    d2 = fake.offer("call", "deliver", ev, run_id="")                              # idempotent: the same event again
    _run(fake, store, _answered(fake, d2))
    assert fake.answer(start)["output"]["accepted"] is True
    assert fake.answer(d1)["output"]["status"] == "deferred" and fake.answer(d2) == fake.answer(d1)
    assert None not in fake.answer(st)["output"].values()                          # round 0 failed on nulls
    assert fake.answer(s1)["output"]["stopped"] is True
    s = store.one("SELECT discovery_error FROM sessions WHERE run_id='check-run_id'")
    assert s["discovery_error"]                                                    # no token, nothing to ask: recorded
