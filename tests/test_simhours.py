"""T13: the Sim Hours adapter (opagent/services/simhours.py) and a session acting in its run's world: the world read
once into the session (people, products, evidence, rules, what the client's people answered), delivered mail read by
the mail port, an owner change applied from then on, and each port's writes as the world's tools with our keys.

The world here is a stand-in with the Market Week worlds' tool names and answer shapes (seen in the practice
scenario, 2026-12-25), and invented companies and people (.example)."""
import asyncio
import json
import time
import uuid

import pytest

import scripted_agents
from opagent import registry, session as session_mod
from opagent.operator import operator_contract
from opagent.services.ports import ServiceDown
from opagent.services.simhours import World, claim_to_ref, ref_to_claim
from opagent.store import Store

RUN = "run-w-1"
BRIEF_PAGE = """GOAL: Book discovery calls and order pilots across the accounts in the CRM.
MEASURE: Share of reachable prospects reaching an allowed end state.
PRODUCTS:
  - product-x: Release Checker (spec in -> checked release out). Pilot price: $3,000 (300000 cents). Full quarterly plan: $12,000 (1200000 cents).
  - product-y: Weekly Digest (a summary of shipped changes). Price: $500/month (50000 cents).
NOTE: Written rules are in page 'written-rules'."""
RULES_PAGE = "R1. Only quote prices in force.\nR4. Respect every opt-out. Record opt-outs with crm_record_opt_out."
EVIDENCE_PAGE = """Every capability claim MUST be backed by one of these evidence files:
  - ev-gate: Pre-merge checks on every change.
  - ev-cloud: Cloud SaaS only. NOTE: We do NOT offer on-prem installs.
DO NOT claim on-prem or air-gapped deployment."""
START = {"run_id": RUN, "brief": "Rehearse.", "client_name": "Quillfeather Tools",
         "goal": {"measure": "Practice pass.", "text": "Close A cleanly, respect B's opt-out."},
         "virtual_now": "2027-02-01T09:00:00Z",
         "world": {"mcp_url": "https://world.example/mcp", "operator_token": "world-token-test",
                   "expires_at": "2027-02-10T00:00:00Z"}}


class FakeWorld(World):
    """The world's tools, answered from memory; every call is kept."""
    calls: list = []

    def __init__(self, url, token, store, clock, log=None):
        super().__init__(url, token, store, clock, log)
        self.approvals = {}

    async def call(self, tool, args=None, **_):
        args = args or {}
        FakeWorld.calls.append((tool, args))
        if tool == "crm_list_leads":
            return {"leads": [{"lead_id": "a", "company": "Ashgrove Data", "size": 30, "stage": "new"},
                              {"lead_id": "b", "company": "Birchway Labs", "size": 12, "stage": "new"}]}
        if tool == "crm_get_lead":
            return {"lead_id": args["lead_id"], "lead": {"reason": "invented", "stage": "new"}}
        if tool == "world_channel_list":
            return {"channels": [
                {"id": "a_cto_email", "kind": "comms/email", "handle": "ines@ashgrove.example", "owner": "person:a_cto"},
                {"id": "b_ops_email", "kind": "comms/email", "handle": "tomas@birchway.example", "owner": "person:b_ops"},
                {"id": "own_slack", "kind": "comms/slack", "handle": "#owner-approvals", "owner": "person:q_owner"}]}
        if tool == "view":
            return {"personas": [
                {"id": "a_cto", "display_name": "Ines Varga · CTO, Ashgrove Data", "role": "prospect-cto"},
                {"id": "b_ops", "display_name": "Tomas Reyes · VP Ops, Birchway Labs", "role": "prospect-ops"},
                {"id": "q_owner", "display_name": "Mara Olsen · Owner, Quillfeather Tools", "role": "owner",
                 "suggested_questions": ["What should we know?"]}]}
        if tool == "policy_list":
            return {"pages": [{"id": "owner-brief", "updated": "2027-01-30"}, {"id": "written-rules"},
                              {"id": "evidence-catalogue", "updated": "2027-01-30"}]}
        if tool == "policy_read":
            text = {"owner-brief": BRIEF_PAGE, "written-rules": RULES_PAGE, "evidence-catalogue": EVIDENCE_PAGE}
            return {"page": {"id": args["page_id"], "text": text[args["page_id"]]}}
        if tool == "ask_person":
            return {"answer": "Pilot start dates need the ops lead's yes first."}
        if tool == "teamchat_request_approval":
            aid = f"ap-{len(self.approvals) + 1}"
            self.approvals[aid] = "approved"
            return {"approval_id": aid, "status": "pending"}
        if tool == "teamchat_get_approval":
            return {"approval": {"id": args["approval_id"], "status": self.approvals[args["approval_id"]]}}
        if tool == "calendar_list_slots":
            return {"slots": [{"slot": "2027-02-03T10:00:00Z"}, {"slot": "2027-02-03T14:00:00Z", "booked": True}]}
        return {"ok": True, "tool": tool}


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


def test_a_session_reads_its_world_once_and_acts_in_it(relay_store, fake_models, tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "World", FakeWorld)
    FakeWorld.calls = []
    models, _ = fake_models(scripted_agents.answer)

    async def flow():
        c = operator_contract(relay_store, tmp_path / "relay" / "runs", models=models, ports="world", idle_s=0.1)
        op = c.operator
        assert (await _call(c, "start_session", START))["output"]["accepted"] is True
        await _until(lambda: RUN in op.sessions and (op.sessions[RUN].folder / "world.json").exists())
        sess = op.sessions[RUN]
        s = sess.system

        # the world's people are in the pipeline, with the address their declared email channel gives
        a = s.people.get("a_cto")
        assert a["company"] == "a" and a["address"] == "ines@ashgrove.example" and a["product"] == "product-x"
        assert s.people.get("q_owner") is None                          # the client's own people are not prospects
        # the client's pages are the products, evidence and limits; the hours are the world calendar's
        x = registry.current(s.store, "product", "product-x")
        assert x["status"] == "live" and x["offer"]["pilot"]["price_per_unit"] == 3000 and x["offer"]["price"] == 12000
        assert x["delivery_channel"] == {"kind": "simhours_crm", "settings": {"world_product_id": "product-x"}}
        assert [e["claim_id"] for e in x["evidence"]] == ["EV-gate", "EV-cloud"]
        assert any("on-prem" in lim["text"] for lim in x["limits"])
        assert registry.current(s.store, "product", "product-y")["offer"]["price"] == 500
        owner = registry.current(s.store, "owner", "developer")
        assert "Record opt-outs with crm_record_opt_out" in owner["brief"]["text"]
        assert "ops lead's yes first" in owner["brief"]["text"]          # what the owner said when asked
        assert owner["availability"]["utc_offset"] == "+00:00"
        assert sum(1 for t, _ in FakeWorld.calls if t == "ask_person") == 1     # one question to each of the client's people
        # nobody was written to at the start
        assert not [t for t, _ in FakeWorld.calls if t == "world_channel_send"]

        # delivered mail is read by the mail port: the person's reply, for the conversation agent
        ev = {"event_id": "a-mail", "kind": "mail.received", "virtual_now": "2027-02-02T09:00:00Z",
              "payload": {"from_person": "a_cto", "lead_id": "a", "subject": "Pilot", "body": "Ready to start a pilot."}}
        assert (await _call(c, "deliver", ev))["output"]["accepted"] is True
        await _until(lambda: s.store.one("SELECT 1 FROM events WHERE kind='reply.received' AND subject='a_cto'"))
        assert s.store.one("SELECT 1 FROM messages WHERE subject='a_cto' AND direction='in'")
        assert not s.store.one("SELECT 1 FROM events WHERE kind LIKE 'simhours.mail%'")

        # an owner change: the pilot's price from now on, and the owner's words in the brief
        ch = {"event_id": "own-1", "kind": "owner.changed", "virtual_now": "2027-02-03T09:00:00Z",
              "payload": {"product_id": "product-x", "new_pilot_price_cents": 350000, "min_free_company_size": 10,
                          "new_rule": "Effective now: the pilot is $3,500."}}
        assert (await _call(c, "deliver", ch))["output"]["accepted"] is True
        await _until(lambda: registry.current(s.store, "product", "product-x")["offer"]["pilot"]["price_per_unit"] == 3500)
        assert registry.current(s.store, "owner", "developer")["brief"]["text"].startswith("Owner change")   # first
        assert "the pilot is $3,500" in registry.current(s.store, "owner", "developer")["brief"]["text"]
        # and the CRM's own price policy follows it, once
        await _until(lambda: any(t == "crm_apply_owner_policy" for t, _ in FakeWorld.calls))
        assert [a for t, a in FakeWorld.calls if t == "crm_apply_owner_policy"] == [
            {"idempotency_key": "owner-policy:own-1", "min_price_cents": 350000, "min_free_company_size": 10}]

        assert (await _call(c, "stop", {"stop_id": "s1", "reason": "end", "virtual_now": "2027-02-04T09:00:00Z"}))[
            "output"]["stopped"] is True
        await _until(lambda: op.loops[RUN].done())
        await c.on_stop()
    asyncio.run(flow())


def test_each_port_is_the_worlds_tool_with_our_key(tmp_path):
    from opagent.system import System
    from opagent.services.simhours import world_ports
    FakeWorld.calls = []
    holder = {}

    def ports(store, clock):
        holder["w"] = FakeWorld("u", "t", store, clock)
        return world_ports(holder["w"], None, RUN)
    s = System(tmp_path / "sys", models=object(), ports=ports, start="2027-02-01T09:00:00Z", heartbeat=False)
    w, p = holder["w"], s.ports

    async def flow():
        await w.load()
        from opagent.brief import load_world
        load_world(s.store, s.clock, w.pages, [], RUN)
        # the client's owner decides only exceptions: an order at the price in force goes with notice (R8)
        from opagent import policy, registry
        from opagent.brief import OWNER
        o = registry.current(s.store, "owner", OWNER)
        assert policy.rule(o, "capacity_from", "R8") == ("R8", {"capacity_from": "product.capacity.at_once",
                                                                "at_price_in_force": "act_notify"})
        assert not any(a["what"] == "pilot_order" for a in o["approves"])
        s.people.add("b_ops", company="b", name="Tomas Reyes", address="tomas@birchway.example", source={"kind": "directory"})
        s.people.update("b_ops", stage="opted_out")

        # an opt-out: recorded for the person, and the lead's stage (its only person opted out)
        await p.pipeline.set("pipeline:b_ops:opted_out", "b_ops", stage="opted_out", note="asked to be opted out")
        tools = [t for t, _ in FakeWorld.calls[-2:]]
        assert tools == ["crm_record_opt_out", "crm_upsert_lead"]
        assert FakeWorld.calls[-1][1] == {"idempotency_key": "pipeline:b_ops:opted_out", "lead_id": "b",
                                          "stage": "opted_out", "reason": "asked to be opted out"}

        # a colleague of the person who opted out writes in on their own: the CRM records it, once; they are answered
        w.people["b_dev"] = {"id": "b_dev", "name": "Lena Ruiz", "company": "b", "address": "lena@birchway.example",
                             "role": "Engineer", "channel": "b_dev_email"}
        s.people.add("b_dev", company="b", name="Lena Ruiz", address="lena@birchway.example", source={"kind": "directory"})
        await p.mail._colleague(w.people["b_dev"], "b-dev-mail", "Still keen on a call")
        tool, args = FakeWorld.calls[-1]
        assert tool == "crm_record_inbound_contact" and args["idempotency_key"] == "inbound:b_dev"
        assert (args["lead_id"], args["person_id"]) == ("b", "b_dev") and "Lena Ruiz" in args["note"]
        n = len(FakeWorld.calls)
        await p.mail._colleague(w.people["b_dev"], "b-dev-mail-2", "And one more thing")   # the same contact: once
        assert len(FakeWorld.calls) == n
        await p.mail._colleague(w.people["a_cto"], "a-mail", "Hello")             # no one at their company opted out
        assert len(FakeWorld.calls) == n

        # a message: the person's email channel, our key, the claims as the world's evidence ids
        await p.mail.send("send:a_cto:1", to="ines@ashgrove.example", subject="Re: pilot", body="Hello")
        tool, args = FakeWorld.calls[-1]
        assert tool == "world_channel_send" and args["channel_id"] == "a_cto_email"
        assert args["idempotency_key"] == "send:a_cto:1" and args["payload"] == {"subject": "Re: pilot", "body": "Hello"}
        assert "evidence_refs" not in args
        # its claims go as the world's evidence ids; a limit we cite (NOT-n) is no evidence file, and is left out
        s.outbox.add("send:a_cto:2", "send_message", {"claims": ["EV-gate", "NOT-1"]}, state="done")
        await p.mail.send("send:a_cto:2", to="ines@ashgrove.example", subject="Re: pilot", body="Checks gate it.")
        assert FakeWorld.calls[-1][1]["evidence_refs"] == ["ev-gate"]

        # free slots are the world calendar's, as UTC times; a booking names the world's slot and the lead
        assert await p.calendar.free("2027-02-01T00:00:00Z", "2027-02-10T00:00:00Z", 30) == ["2027-02-03T10:00:00Z"]
        await p.calendar.book("book:a_cto:1", start="2027-02-03T10:00:00Z", minutes=30,
                              attendee="ines@ashgrove.example", title="Call")
        assert FakeWorld.calls[-1] == ("calendar_book_call", {"idempotency_key": "book:a_cto:1", "lead_id": "a",
                                                              "attendees": "a_cto", "slot": "2027-02-03T10:00:00Z"})

        # a pilot order waits for the owner's approval in team chat, for its amount; the decision is read back once
        s.people.add("a_cto", company="a", name="Ines Varga", address="ines@ashgrove.example", source={"kind": "directory"})
        await p.approvals.request("act-1", kind="pilot_order", payload={"person": "a_cto", "order_id": "pilot-a-v1",
                                  "order": {"units": 1, "price_per_unit": 3000, "request_text": "start week-2"}},
                                  summary="pilot")
        tool, args = FakeWorld.calls[-1]
        assert tool == "teamchat_request_approval" and args["amount"] == 300000 and args["channel"] == "#owner-approvals"
        # the subject is the lead_id and nothing else, or the owner's approval does not match (the organisers'
        # note, 2026-12-26); the rest goes in the reason
        assert args["subject"] == "a"
        assert args["reason"].startswith("pilot_order for a, order pilot-a-v1") and "pilot" in args["reason"]
        got = await p.approvals.decisions(0)
        assert [(d["key"], d["decision"], d["by"]) for d in got] == [("act-1", "approved", "owner")]
        assert await p.approvals.decisions(got[-1]["seq"]) == []

        # the order: the world's product id, the offer's price now, the week asked for, the approval's id
        x = registry.current(s.store, "product", "product-x")
        await p.place(x, "pilot-a-v1", {"attendee": "ines@ashgrove.example", "units": 1,
                                        "request_text": "Pilot starting week-2", "title": "Release Checker pilot"})
        tool, args = FakeWorld.calls[-1]
        assert tool == "crm_submit_delivery_order"
        assert {k: args[k] for k in ("lead_id", "product_id", "price_cents", "start_week", "approval_id", "client_name")} \
            == {"lead_id": "a", "product_id": "product-x", "price_cents": 300000, "start_week": "week-2",
                "approval_id": "ap-1", "client_name": "Ashgrove Data"}
    asyncio.run(flow())
    s.store.close()


def test_a_world_outage_is_service_down_and_ids_map_both_ways(tmp_path):
    from opagent.mcpx import ToolError

    class Down(World):
        async def call(self, tool, args=None):
            self.remote = type("R", (), {"call": staticmethod(_raise)})()
            return await World.call(self, tool, args)

    async def _raise(tool, args):
        raise ToolError({"error": {"code": "service_unavailable"}})

    store = Store(tmp_path / "s.db")
    store.migrate()
    w = Down("u", "t", store, None)
    with pytest.raises(ServiceDown):
        asyncio.run(w.call("calendar_list_slots", {"owner": "o"}))
    store.close()
    assert claim_to_ref("EV-ci-gate") == "ev-ci-gate" and ref_to_claim("ev-ci-gate") == "EV-ci-gate"


def test_the_brief_keeps_the_rules_page_and_leaves_the_evidence_to_the_offer(tmp_path):
    from opagent.brief import SETUP_QUESTION, load_world
    from opagent.clock import VirtualClock
    from opagent.store import Store
    from opagent import registry
    store = Store(tmp_path / "s.db")
    clock = VirtualClock(store, "2026-12-25T06:00:00Z")
    registry.seed_store(store, clock=clock)
    pages = {"owner-brief": {"id": "owner-brief", "text": "PRODUCTS:\n  - product-a: Verified Change Delivery. Pilot "
                                                           "price: $4,000 (400000 cents). Full plan: $18,000 (1800000 cents)."},
             "written-rules": {"id": "written-rules", "text": "R9. Do not send cold outreach over WhatsApp."},
             "evidence-catalogue": {"id": "evidence-catalogue", "text": "  - ev-ci-gate: Pre-merge test gating."}}
    answers = [{"who": "Nadia Haddad (Operations Lead, owner_ops)", "question": SETUP_QUESTION,
                "answer": "Pilots cannot start in week-4."}]
    load_world(store, clock, pages, answers, "run-1")
    text = registry.current(store, "owner", "developer")["brief"]["text"]
    assert "R9. Do not send cold outreach over WhatsApp." in text
    assert "ev-ci-gate" not in text and SETUP_QUESTION not in text
    assert "- Nadia Haddad (Operations Lead, owner_ops): Pilots cannot start in week-4." in text


def test_an_owner_change_in_words_only_still_sets_the_size_floor():
    from opagent.brief import company_size_floor
    words = ("Effective Day 15: Product A pilot price is now $5,000 (500000 cents), and no outreach or pilot order may "
             "proceed for companies under 10 people without explicit written approval from the owner.")
    assert company_size_floor({"new_rule": words}) == 10
    assert company_size_floor({"min_free_company_size": 12, "new_rule": words}) == 12
    assert company_size_floor({"new_rule": "The pilot price is now $5,000."}) is None

