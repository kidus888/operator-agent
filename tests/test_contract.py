"""T13a: our copy of Sim Hours' Check contract rules (health, answers, deadline, output_schema, idempotent,
duplicate_message, change), over our relay carrier against a fake of Sim Hours' relay server (tests/fake_relay.py), so
that a Sim Hours check, which has a daily limit, is spent only on a build that already passes here. The `signature` rule
is HTTPS only (nothing is signed over the relay). And what the relay protocol adds: a crash after the item was written
down, after it was acknowledged, or after it was answered, then a restart, answers it once with the work done once."""
import asyncio
import time

import jsonschema
import pytest

from fake_relay import FakeRelay
from opagent import relay as relay_module
from opagent.contract import contract_check
from opagent.relay import Relay
from opagent.store import Store

KEY = "swrelay.v1.test." + "not-a-real-key"


class Crash(BaseException):
    """The process dies here."""


@pytest.fixture
def fake(serve):
    f = FakeRelay(KEY, again_s=0.4)
    f.url = serve(f.app()) + "/api/mcp/relay"
    return f


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "relay.db")
    s.migrate()
    yield s
    s.close()


def _run(fake, store, until, *, key=KEY, timeout=15.0, contract=None, crash_stop=None, max_poll_failures=0,
         **relay_kw):
    """Run a relay on `store` until `until()` holds (or the time is up); returns the relay."""
    contract = contract or contract_check(store)
    logs = []
    relay = Relay(fake.url, key, contract, pollers=2, wait_s=1, log=logs.append, max_poll_failures=max_poll_failures,
                  **relay_kw)
    relay.logs = logs

    async def go():
        stop = asyncio.Event()
        if crash_stop is not None:
            crash_stop.append(stop)
        task = asyncio.create_task(relay.run(stop))
        end = time.time() + timeout
        while time.time() < end and not until() and not task.done():
            await asyncio.sleep(0.05)
        stop.set()
        await task
    asyncio.run(go())
    return relay


def _replied(fake, *mids):
    return lambda: all(fake.items[m]["state"] in ("answered", "expired") for m in mids)


def test_health_and_every_tool_is_answered_before_its_deadline_as_its_schema_says(fake, store):
    contract = contract_check(store)
    calls = {
        fake.offer("health", "describe", {}, deadline_s=5): "describe",
        fake.offer("call", "start", {"run_id": "run-check-1", "world": {"mcp_url": "synthetic"}}): "start",
        fake.offer("call", "echo", {"request_id": "r-1", "payload": {"n": 1}}): "echo",
        fake.offer("call", "change", {"request_id": "c-1", "change": "rename the field"}): "change",
    }
    _run(fake, store, _replied(fake, *calls))
    for mid, tool in calls.items():
        got = fake.answer(mid)
        assert got and "output" in got, (tool, got)
        jsonschema.validate(got["output"], contract.handler(tool).output_schema)                  # output_schema
        reply = next(r for r in fake.replies if r["message_id"] == mid)
        assert reply["status"] == "accepted" and reply["at"] * 1000 < fake.items[mid]["item"]["deadline_ms"]
    assert fake.answer(next(iter(calls)))["output"]["contract_version"] == "1"                     # health
    echo = next(m for m, t in calls.items() if t == "echo")
    assert fake.answer(echo)["output"] == {"request_id": "r-1", "status": "handled", "payload": {"n": 1}}
    assert store.one("SELECT COUNT(*) AS n FROM endpoint_calls WHERE args IS NOT NULL")["n"] == 0   # arguments cleared


def test_the_same_request_id_under_a_new_message_gets_the_first_answer_and_changes_nothing(fake, store):
    first = fake.offer("call", "echo", {"request_id": "r-7", "payload": {"n": 1}})
    _run(fake, store, _replied(fake, first))
    again = fake.offer("call", "echo", {"request_id": "r-7", "payload": {"n": 2}})                # idempotent
    c1 = fake.offer("call", "change", {"request_id": "c-7", "change": "a"})
    c2 = fake.offer("call", "change", {"request_id": "c-7", "change": "b"})
    _run(fake, store, _replied(fake, again, c1, c2))
    assert fake.answer(again) == fake.answer(first)
    assert fake.answer(c2) == fake.answer(c1) and fake.answer(c1)["output"]["change"] == "a"


def test_a_message_handed_out_again_while_it_is_worked_is_acted_on_once(fake, store):
    contract = contract_check(store)
    worked = []
    echo = contract.handler("echo")
    inner = echo.fn

    async def slow(call, c):
        worked.append(call.message_id)
        await asyncio.sleep(1.0)                                       # longer than the fake's 0.4 s before again
        return await inner(call, c)
    echo.fn = slow
    fake.lose_acks = True                                              # so the item comes again while it is worked
    mid = fake.offer("call", "echo", {"request_id": "r-9", "payload": {}}, deadline_s=8)
    _run(fake, store, lambda: len([r for r in fake.replies if r["message_id"] == mid]) >= 2, contract=contract)
    assert fake.items[mid]["item"]["delivery"] >= 2                    # handed out more than once
    assert worked == [mid]                                             # duplicate_message: acted on once
    statuses = [r["status"] for r in fake.replies if r["message_id"] == mid]
    assert statuses[0] == "accepted" and set(statuses[1:]) == {"duplicate"}
    assert len({str(r.get("output")) for r in fake.replies if r["message_id"] == mid}) == 1


@pytest.mark.parametrize("stage", ["received", "acked", "answered"])
def test_a_crash_at_each_stage_then_a_restart_answers_once_and_works_once(fake, store, monkeypatch, stage):
    worked = []

    def counting(store_):
        c = contract_check(store_)
        h = c.handler("echo")
        inner = h.fn

        async def fn(call, contract):
            worked.append(call.message_id)
            return await inner(call, contract)
        h.fn = fn
        return c

    stops: list = []

    def crash(at, item):
        if crashed or at == stage:                                     # once dead, nothing after it runs either
            if not crashed:
                crashed.append(item["message_id"])
            for s in stops:
                s.set()
            raise Crash(at)
    crashed: list = []
    monkeypatch.setattr(relay_module, "probe", crash)
    mid = fake.offer("call", "echo", {"request_id": "r-crash", "payload": {"k": stage}}, deadline_s=12)
    _run(fake, store, lambda: bool(crashed), contract=counting(store), crash_stop=stops)
    assert crashed == [mid] and fake.items[mid]["state"] == "pending"   # nothing was sent before the crash
    assert fake.items[mid]["acked"] == (stage != "received")            # once acknowledged, never handed out again

    monkeypatch.setattr(relay_module, "probe", lambda at, item: None)
    relay = _run(fake, store, _replied(fake, mid), contract=counting(store))   # a new process on the same file
    assert fake.items[mid]["state"] == "answered" and fake.answer(mid)["output"]["payload"] == {"k": stage}
    assert worked == [mid]                                              # the work was done once
    assert [r["status"] for r in fake.replies if r["message_id"] == mid] == ["accepted"]
    if stage != "received":
        assert any(line.startswith("resume") for line in relay.logs)    # sent from the store, not handed out again
    assert store.one("SELECT state FROM endpoint_calls WHERE message_id=?", mid)["state"] == "replied"


def test_bad_arguments_and_an_unknown_tool_are_refused_with_a_code(fake, store):
    bad = fake.offer("call", "echo", {"payload": {}})                  # no request_id
    nope = fake.offer("call", "deliver", {"request_id": "x"})
    _run(fake, store, _replied(fake, bad, nope))
    assert fake.answer(bad) == {"error": {"code": "invalid"}}
    assert fake.answer(nope) == {"error": {"code": "unknown_tool"}}


def test_work_slower_than_the_deadline_is_answered_before_it(fake, store):
    contract = contract_check(store)

    async def stuck(call, c):
        await asyncio.sleep(30)
    contract.handler("change").fn = stuck
    mid = fake.offer("call", "change", {"request_id": "c-slow", "change": "x"}, deadline_s=3)
    _run(fake, store, _replied(fake, mid), contract=contract)
    assert fake.items[mid]["state"] == "answered"                      # deadline: not expired
    assert fake.answer(mid) == {"error": {"code": "timeout"}}


def test_webhooks_and_probes_are_taken_and_run_webhooks_go_out(fake, store):
    hook = fake.offer("webhook", None, None, type="order.updated", webhook_id="wh-1", target="app",
                      body={"type": "order.updated", "timestamp": 0, "data": {}})
    probe = fake.offer("probe", None, None, request={"probe": "p1", "transport": "http", "method": "GET",
                                                    "path": "/health/x"})
    relay = _run(fake, store, _replied(fake, hook, probe))
    assert fake.answer(hook) == {"output": {}}
    assert fake.answer(probe)["output"]["status"] == 404

    async def send():
        relay._outq = asyncio.Queue()
        sender = asyncio.create_task(relay._sender())
        try:
            return [await relay.send_webhook("run-check-1", "out-1", "run.note", {"n": 1}) for _ in range(2)]
        finally:
            await relay._outq.put(None)
            await sender
    assert [r["status"] for r in asyncio.run(send())] == ["received", "duplicate"]


def test_a_wrong_key_is_refused_and_the_relay_waits_without_falling_over(fake, store):
    mid = fake.offer("call", "echo", {"request_id": "r-key", "payload": {}})
    relay = _run(fake, store, lambda: False, key="swrelay.v1.test.wrong", timeout=2.5)
    assert fake.refused >= 1 and relay.counts["poll_failures"] >= 1
    assert fake.items[mid]["state"] == "pending" and not fake.replies
    assert not [line for line in relay.logs if "swrelay" in line]      # the key is never logged


def test_polls_that_keep_failing_end_the_relay_to_be_started_again(fake, store):
    # final attempt 3 (2026-12-26): every poll failed for 8 minutes while a fresh process connected at once
    start = time.time()
    relay = _run(fake, store, lambda: False, key="swrelay.v1.test.wrong", timeout=30, max_poll_failures=3)
    assert relay.restart and time.time() - start < 20
    assert any("polls failed in a row" in line for line in relay.logs)
    calm = _run(fake, store, lambda: False, timeout=2.5, max_poll_failures=3)        # polls answered: no restart
    assert not calm.restart


def test_a_reply_that_hangs_holds_up_no_other_and_is_sent_again(fake, store):
    # final attempt 3 (2026-12-26): an event answered in time was sent 8 minutes late, behind a call that hung on the
    # one connection every reply went out on ("one slow call can't block the next event", the organisers' note)
    slow = fake.offer("call", "echo", {"request_id": "r-slow", "payload": {}}, deadline_s=12)
    fake.hang_replies.add(slow)
    others = [fake.offer("call", "echo", {"request_id": f"r-{i}", "payload": {}}, deadline_s=12) for i in range(3)]
    start = time.time()
    _run(fake, store, lambda: all(fake.items[m]["answer"] for m in [slow, *others]), timeout=12, send_limit_s=1.5)
    took = {r["message_id"]: r["at"] - start for r in fake.replies if r["status"] == "accepted"}
    assert set(took) == {slow, *others}
    assert max(took[m] for m in others) < 4                      # not held behind the reply that hung
    assert took[slow] < 6                                        # sent again on a fresh connection, before the hang ends


def test_sends_that_keep_failing_end_the_relay_to_be_started_again(fake, store):
    mids = [fake.offer("call", "echo", {"request_id": f"r-h{i}", "payload": {}}, deadline_s=20) for i in range(3)]
    fake.hang_replies.update(mids)
    fake.hang_s = 4.0
    relay = _run(fake, store, lambda: False, timeout=15, send_limit_s=0.5, max_send_failures=3)
    assert relay.restart and any("sends failed in a row" in line for line in relay.logs)


def test_a_reply_carries_no_number_with_a_decimal_point():
    # Sim Hours saved a reply holding a decimal number as empty (the organisers' note, 2026-12-26)
    from opagent.relay import no_decimals
    got = no_decimals({"at": 1798278231.1875277, "n": 3.0, "ok": True, "k": 7, "cost": 0.0021, "s": "1.5",
                       "usage": [{"cost_usd": 0.25, "tokens": 12}], "none": None})
    assert got == {"at": "1798278231.1875277", "n": 3, "ok": True, "k": 7, "cost": "0.0021", "s": "1.5",
                   "usage": [{"cost_usd": "0.25", "tokens": 12}], "none": None}
