"""T6: the ports on the local sandbox. Every write is one effect per key, faults behave as Sim Hours' might, mail
reaches only sandbox people, and a product's registry entry picks its delivery channel."""
import asyncio
import copy

import pytest

from opagent import registry
from opagent.clock import VirtualClock
from opagent.services.channels import local_ports
from opagent.services.factory import STANDIN_NOTE, FactoryChannel, standin_app
from opagent.services.local import LocalWorld
from opagent.services.ports import NotAllowed, ServiceDown

SEED = registry.load()
OWNER = SEED.owners["developer"]
SECRET = "whsec_" + "c2VjcmV0LWZvci10ZXN0cy1vbmx5LTEyMzQ1Ng=="        # a test-only key
DANA = "dana@quillfern.example"


@pytest.fixture
def world(tmp_path):
    w = LocalWorld(tmp_path / "world.db", VirtualClock(start="2026-12-28T06:00:00Z"), OWNER)   # Monday 09:00 local
    w.add_company("quillfern", "Quillfern Analytics", sector="analytics", stack="Python (Django)",
                  notes="refund-approval service with a backlog of rule changes")
    w.add_person("p-dana", "quillfern", "Dana", DANA, role="engineering lead")
    w.add_company("kestrel", "Kestrel Grid", sector="energy", stack="Go and Python")
    w.add_person("p-priya", "kestrel", "Priya", "priya@kestrel.test", role="platform manager")
    return w


def run(coro):
    return asyncio.run(coro)


# --- mail ---------------------------------------------------------------------------------------------------------

def test_mail_goes_only_to_people_in_the_sandbox_directory(world):
    mail = world.ports().mail
    assert run(mail.send("send:p-dana:t1:1", to=DANA, subject="Hello", body="Hi"))["message_id"]
    with pytest.raises(NotAllowed, match="not in the sandbox directory"):
        run(mail.send("send:x:1", to="ravi@quillfern.example", subject="Hello", body="Hi"))
    with pytest.raises(ValueError, match="reserved domain"):
        world.add_person("p-real", "quillfern", "Real", "someone@company.com")


def test_a_repeated_send_is_one_message(world):
    mail = world.ports().mail
    first = run(mail.send("send:p-dana:t1:1", to=DANA, subject="Hello", body="Hi"))
    again = run(mail.send("send:p-dana:t1:1", to=DANA, subject="Hello", body="Hi"))
    assert first == again and len(world.sent(DANA)) == 1
    assert run(mail.find("send:p-dana:t1:1")) == first and run(mail.find("send:p-dana:t1:2")) is None


def test_a_lost_reply_is_found_by_its_key_and_never_sent_twice(world):
    mail = world.ports().mail
    world.fault("mail", "lost_reply")
    with pytest.raises(ServiceDown, match="reply was lost"):
        run(mail.send("send:p-dana:t1:1", to=DANA, subject="Hello", body="Hi"))
    found = run(mail.find("send:p-dana:t1:1"))                     # what the outbox does before any retry (T9)
    assert found and run(mail.send("send:p-dana:t1:1", to=DANA, subject="Hello", body="Hi")) == found
    assert len(world.sent(DANA)) == 1


def test_a_service_that_is_down_comes_back_on_the_virtual_clock(world):
    mail = world.ports().mail
    world.fault("mail", "down", minutes=30)
    with pytest.raises(ServiceDown, match="down until"):
        run(mail.send("send:p-dana:t1:1", to=DANA, subject="Hello", body="Hi"))
    world.clock.advance(minutes=31)
    assert run(mail.send("send:p-dana:t1:1", to=DANA, subject="Hello", body="Hi"))


def test_the_inbox_keeps_order_through_duplicates_and_delays(world):
    mail = world.ports().mail
    a = world.receive(DANA, "Re: Hello", "Tell me more.")
    world.fault("mail", "duplicate")
    b = world.receive(DANA, "Re: Hello", "Also, Tuesday?")
    world.fault("mail", "delay", minutes=60)
    c = world.receive(DANA, "Re: Hello", "Sorry, one more thing.")
    first = run(mail.inbox(0))
    assert [m["event_id"] for m in first] == [a, b, b]               # the duplicate keeps its event id: T9 dedups on it
    assert first[0]["from"] == DANA and first[0]["body"] == "Tell me more."
    assert run(mail.inbox(first[-1]["seq"])) == []                    # the delayed one is not here yet
    world.clock.advance(minutes=61)
    later = run(mail.inbox(first[-1]["seq"]))
    assert [m["event_id"] for m in later] == [c] and later[0]["seq"] > first[-1]["seq"]


# --- directory, pipeline, approvals, owner --------------------------------------------------------------------------

def test_directory_search_filters_and_lists_people(world):
    d = world.ports().directory
    assert [c["id"] for c in run(d.search(stack="python"))] == ["kestrel", "quillfern"]
    found = run(d.search(text="refund"))
    assert [c["id"] for c in found] == ["quillfern"] and found[0]["people"][0]["address"] == DANA
    assert run(d.person("p-priya"))["company"] == "kestrel"


def test_pipeline_records_the_stage_the_owner_sees(world):
    p = world.ports().pipeline
    run(p.set("stage:p-dana:contacted", "p-dana", stage="contacted", note="first message sent"))
    run(p.set("stage:p-dana:contacted", "p-dana", stage="contacted", note="again"))
    assert run(p.get("p-dana"))["note"] == "first message sent"


def test_approvals_wait_for_the_owner_and_report_the_decision(world):
    a = world.ports().approvals
    assert run(a.request("appr:1", kind="price_or_discount_message", payload={"body": "$350"}, summary="price"))["status"] == "pending"
    run(a.request("appr:1", kind="price_or_discount_message", payload={"body": "$350"}, summary="price"))
    assert run(a.decisions(0)) == []
    world.decide("appr:1", "edited", edited={"body": "$350 per accepted change"}, note="clearer")
    [d] = run(a.decisions(0))
    assert (d["key"], d["decision"], d["by"], d["edited"]) == ("appr:1", "edited", "owner", {"body": "$350 per accepted change"})
    assert run(a.find("appr:1"))["status"] == "edited"
    with pytest.raises(ValueError):
        world.decide("appr:unknown", "approved")


def test_the_owner_channel_carries_notes_out_and_commands_in(world):
    o = world.ports().owner
    run(o.notify("note:1", subject="Booked", text="Call with Dana"))
    run(o.notify("note:1", subject="Booked", text="Call with Dana"))
    assert len(world.notes_to_owner()) == 1
    world.owner_says("command", {"command": "kill", "why": "pause"})
    [e] = run(o.events(0))
    assert (e["kind"], e["body"]["command"]) == ("command", "kill")


def test_the_calendar_books_only_free_slots_inside_the_owner_hours(world):
    cal = world.ports().calendar
    slots = run(cal.free("2026-12-28T06:00:00Z", "2026-12-29T06:00:00Z", 60))
    assert slots[0] == "2026-12-28T07:00:00Z"                         # 10:00 local, when the owner's hours start
    b = run(cal.book("call:p-dana", start=slots[0], minutes=60, attendee=DANA, title="Intro call"))
    assert run(cal.book("call:p-dana", start=slots[0], minutes=60, attendee=DANA, title="Intro call")) == b
    assert run(cal.free("2026-12-28T06:00:00Z", "2026-12-29T06:00:00Z", 60))[0] == "2026-12-28T08:00:00Z"
    with pytest.raises(NotAllowed, match="already taken"):
        run(cal.book("call:other", start="2026-12-28T07:30:00Z", minutes=30, attendee=DANA, title="x"))
    with pytest.raises(NotAllowed, match="outside the owner's hours"):
        run(cal.book("call:late", start="2026-12-28T12:45:00Z", minutes=30, attendee=DANA, title="x"))   # ends 16:15


# --- delivery channels --------------------------------------------------------------------------------------------------

def test_the_factory_client_places_and_tracks_an_order_on_the_signed_stand_in(world, serve):
    url = serve(standin_app(world, SECRET)) + "/mcp"
    order = {"client_name": "Quillfern Analytics", "request_text": "Refund approvals under $200 go through at once.",
             "virtual_now": world.now()}

    async def go():
        ch = FactoryChannel(url, SECRET, run_id="week-1")
        try:
            placed = await ch.place("pilot-quillfern-1", order)
            again = await ch.place("pilot-quillfern-1", order)
            assert placed == again and placed["accepted"] and placed["state"] == "queued"
            assert (await ch.status("pilot-quillfern-1"))["state"] == "queued"
            world.clock.advance(hours=1)                                  # half the 2-hour lead time
            assert (await ch.status("pilot-quillfern-1"))["state"] == "building"
            world.clock.advance(hours=1)
            live = await ch.status("pilot-quillfern-1")
            assert (live["state"], live["release"], live["note"]) == ("live", "1.0.0", STANDIN_NOTE)
            assert (await ch.status("pilot-unknown"))["state"] == "unknown"
        finally:
            await ch.close()
    run(go())
    assert world.db.one("SELECT COUNT(*) AS n FROM factory_orders")["n"] == 1


def test_a_call_with_the_wrong_signature_is_refused(world, serve):
    url = serve(standin_app(world, SECRET)) + "/mcp"

    async def go():
        ch = FactoryChannel(url, "whsec_" + "d3Jvbmctc2VjcmV0LWZvci10ZXN0cy0xMjM0NQ==", run_id="week-1")
        try:
            with pytest.raises(NotAllowed, match="signature"):
                await ch.place("pilot-x-1", {"client_name": "X", "request_text": "y"})
        finally:
            await ch.close()
    run(go())


def test_order_arguments_are_checked_against_factory_contract_v1(world):
    ch = FactoryChannel("http://unused/mcp", SECRET, run_id="week-1")
    args = ch.arguments("pilot-quillfern-1", {"client_name": "Quillfern", "request_text": "x", "units": 5})
    assert args == {"order_id": "pilot-quillfern-1", "run_id": "week-1", "kind": "new_product",
                    "client_name": "Quillfern", "request_text": "x"}               # pilot terms are not the Factory's
    with pytest.raises(NotAllowed, match="contract v1"):
        ch.arguments("pilot-quillfern-1", {"kind": "pilot", "client_name": "Quillfern"})


def test_each_product_entry_picks_its_own_delivery_channel(world, serve):
    url = serve(standin_app(world, SECRET)) + "/mcp"
    ports = local_ports(world, factory_url=url, factory_secret=SECRET, run_id="week-1")
    harness, clinic = SEED.products["delivery-harness"], SEED.products["spec-clinic"]
    assert ports.channel(harness).kind == "factory_contract_v1"
    assert ports.channel(clinic).kind == "owner_calendar"
    odd = copy.deepcopy(clinic)
    odd["delivery_channel"]["kind"] = "carrier_pigeon"
    with pytest.raises(NotAllowed, match="carrier_pigeon"):
        ports.channel(odd)

    async def go():
        booked = await ports.place(clinic, "clinic-quillfern-1", {"attendee": DANA, "title": "Spec clinic"})
        again = await ports.place(clinic, "clinic-quillfern-1", {"attendee": DANA, "title": "Spec clinic"})
        assert booked == again and booked["state"] == "booked"
        assert (booked["start"], booked["minutes"]) == ("2026-12-28T07:00:00Z", 60)   # the product's 60-minute session
        await ports.delivery["factory_contract_v1"].close()
    run(go())
    assert [n["subject"] for n in world.notes_to_owner()] == ["Booked: Spec clinic"]     # told once
