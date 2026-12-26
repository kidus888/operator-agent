"""T8: the executor, the dispatcher and the outbox, end to end on the local sandbox with the scripted model.

Done when (plan, T8): one prospect goes from new to a booked call. Also: each agent sees only its own tools, the model
never chooses an address or a price, approvals are the owner's records and are checked again when they come back, a
run stops at the kill switch, and the trace never holds a message's text."""
import json
from datetime import timedelta

import pytest

import scripted_agents
from opagent import registry
from opagent.clock import in_windows, offset, parse
from wiring import DANA, OWNER, System


@pytest.fixture
def system(tmp_path, fake_models):
    models, seen = fake_models(scripted_agents.answer)
    s = System(tmp_path, models)
    s.seen = seen
    return s


def test_one_prospect_goes_from_new_to_a_booked_call(system):
    s = system
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.quiet()
    dana = s.people.get("p-dana")
    assert (dana["stage"], dana["fit_score"], dana["product"]) == ("qualified", 0.8, "delivery-harness")
    [request] = s.approvals()                          # the first message waits for the owner (R7: no trust yet)
    assert request["kind"] == "new_message_template" and request["status"] == "pending"
    assert s.world.sent() == []

    s.world.decide(request["key"], "approved")
    s.quiet()
    [first] = s.world.sent(DANA)
    assert first["body"].endswith("Sales assistant to the developer of the delivery harness")
    assert first["body"].startswith("Hi Dana,")
    dana = s.people.get("p-dana")
    assert (dana["stage"], dana["first_messages"], dana["thread"]) == ("contacted", 1, first["thread"])
    assert s.store.one("SELECT state FROM timers WHERE kind='followup.due'")["state"] == "pending"

    s.clock.advance(hours=4)
    s.world.receive(DANA, "Re: Your rule-change backlog", "Thanks, this is timely. Yes, a call would help.",
                    thread=first["thread"])
    s.quiet()
    [booking] = s.world.db.all("SELECT * FROM bookings")
    start = parse(booking["start"])
    av = OWNER["availability"]
    assert in_windows(start, av["windows"], av["utc_offset"]) and booking["attendee"] == DANA
    dana = s.people.get("p-dana")
    assert (dana["stage"], dana["calls_booked"]) == ("call_booked", 1)
    assert s.store.one("SELECT state FROM timers WHERE kind='followup.due'")["state"] == "cancelled"   # she replied
    assert [n["text"] for n in s.world.notes_to_owner()] == [                         # R9: booked and told
        f"Call booked: Dana Reyes (quillfern), {start.astimezone(offset('+03:00')):%a %Y-%m-%d %H:%M} your time, 30 minutes."]
    assert {r["stage"] for r in s.world.db.all("SELECT stage FROM pipeline")} == {"call_booked"}
    assert len(s.approvals()) == 2                    # the confirmation reply waits for the owner, like any new template

    runs = s.store.all("SELECT agent, state FROM runs ORDER BY started_at")
    assert [r["agent"] for r in runs] == ["research", "outreach", "conversation"]
    assert all(r["state"] == "done" for r in runs)
    turns = [r for r in s.trace() if r["outcome"] == "turn"]
    assert all(r["context_manifest"] for r in turns) and {r["agent"] for r in turns} == \
        {"research@1", "outreach@1", "conversation@1"}
    assert "timely" not in (s.trace_dir / "steps.jsonl").read_text()             # no message text in the trace
    assert "Your team keeps a backlog" not in (s.trace_dir / "steps.jsonl").read_text()


def test_each_agent_has_only_its_own_tools(system):
    s = system
    s.people.add("p-dana", company="quillfern", name="Dana Reyes", address=DANA,
                 source={"kind": "directory", "event": "directory:p-dana"})
    s.store.execute("INSERT INTO runs (run_id, agent, agent_version, subject, trigger, state, turn, checkpoint, "
                    "started_at, updated_at) VALUES ('r1', 'research', 1, 'p-dana', '{}', 'done', 0, '{}', '', '')")
    record = registry.agent(s.store, "research")
    result = s.go(s.executor._handle({"tool": "send_message", "args": {
        "message_kind": "first", "subject": "Hi", "body": "Hello", "claims": [], "product": "delivery-harness",
        "template": "t"}}, record, "p-dana", {"kind": "prospect.new"}, "r1", s.executor.tracer("r1"), None, []))
    assert result["outcome"] == "refused" and "research has no tool send_message" in result["reasons"][0]


def test_the_model_cannot_choose_an_address_or_a_price(system):
    s = system
    s.people.add("p-dana", company="quillfern", name="Dana Reyes", address=DANA,
                 source={"kind": "directory", "event": "directory:p-dana"})
    s.people.update("p-dana", stage="pilot_agreed", product="delivery-harness")
    conv, pilot = registry.agent(s.store, "conversation"), registry.agent(s.store, "pilot")
    run = lambda rec, a: s.go(s.executor._handle(a, rec, "p-dana", {"kind": "x"}, "r1", s.executor.tracer("r1"),  # noqa: E731
                                                 None, []))
    to_other = run(conv, {"tool": "send_message", "args": {
        "message_kind": "reply", "subject": "Hi", "body": "x", "claims": [], "product": "delivery-harness",
        "template": "t", "to": "ceo@quillfern.example"}})
    assert to_other["outcome"] == "refused" and "'to' was unexpected" in to_other["reasons"][0]
    priced = run(pilot, {"tool": "order_pilot", "args": {"product": "delivery-harness", "units": 3,
                                                         "request_text": "x", "price_per_unit": 10}})
    assert priced["outcome"] == "refused" and "price_per_unit" in priced["reasons"][0]
    order = run(pilot, {"tool": "order_pilot", "args": {"product": "delivery-harness", "units": 3, "request_text": "x"}})
    assert order["outcome"] == "waiting_for_owner"
    row = s.outbox.get(order["result"]["key"])
    assert row["payload"]["action"]["order"]["price_per_unit"] == 350 and row["payload"]["order_id"] == \
        "pilot-quillfern-v1"


def test_an_approval_is_checked_again_when_it_comes_back(system):
    s = system
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.quiet()
    [request] = s.approvals()
    s.memory.opt_out("p-dana", DANA, source_id="m-x", by="test")       # she opted out while it waited
    s.people.update("p-dana", stage="opted_out")
    s.world.decide(request["key"], "approved")
    s.quiet()
    assert s.world.sent() == []
    assert s.store.one("SELECT state FROM outbox WHERE key='send:p-dana:first'")["state"] == "refused"


def test_an_edited_approval_sends_the_owners_words_and_a_stand_in_cannot_approve_a_price(system):
    s = system
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.quiet()
    [request] = s.approvals()
    body = json.loads(request["payload"])["body"].replace("Would a 30-minute call", "Would a short call")
    s.world.decide(request["key"], "edited", edited={"body": body}, note="Say a short call, not a 30-minute one.")
    s.quiet()
    [sent] = s.world.sent(DANA)
    assert "Would a short call" in sent["body"]
    assert s.store.one("SELECT decision FROM approvals_log")["decision"] == "edited"     # not a clean approval (R7)
    [lesson] = s.executor.memory.entries("business", "developer", prefix="lesson:")   # the note is a lesson
    assert lesson["value"].startswith("Say a short call, not a 30-minute one.") and lesson["source_kind"] == "owner"
    from opagent.context import Assembler
    asm = Assembler(s.store, s.executor.memory, s.clock, owner_id="developer")
    ctx = s.go(asm.assemble(registry.agent(s.store, "outreach"), "p-dana"))
    assert "Say a short call, not a 30-minute one." in ctx.system                     # every later draft sees it

    rec = registry.agent(s.store, "conversation")
    s.people.update("p-dana", last_inbound_at="2026-12-28T07:00:00Z")
    priced = s.go(s.executor._handle({"tool": "send_message", "args": {
        "message_kind": "reply", "subject": "Re: price", "body": "The price is $350 per accepted change.\n\n"
        "Sales assistant to the developer of the delivery harness", "claims": [], "product": "delivery-harness",
        "template": "price-v1"}}, rec, "p-dana", {"kind": "reply.received"}, "r9", s.executor.tracer("r9"), None, []))
    assert priced["outcome"] == "waiting_for_owner" and priced["result"]["needs"] == "price_or_discount_message"
    s.quiet()
    key = [a for a in s.approvals() if a["kind"] == "price_or_discount_message"][0]["key"]
    s.world.decide(key, "approved", by="stand_in")
    s.quiet()
    assert len(s.world.sent(DANA)) == 1                 # the stand-in may not approve a price (owner entry)
    assert s.store.one("SELECT state FROM outbox WHERE action_key=?", key)["state"] == "waiting"


def test_the_kill_switch_stops_a_run_before_the_model_is_asked(system):
    s = system
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.spend.kill(by="owner", why="pause")
    result = s.go(s.executor.run("research", "p-dana", {"kind": "prospect.new", "key": "new:p-dana"}))
    assert result["state"] == "stopped" and s.seen == []


def test_a_held_lease_makes_the_run_wait(system):
    s = system
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.executor._lease("p-dana", "someone-else", "conversation")
    s.quiet()
    assert s.store.one("SELECT state FROM events WHERE key='new:p-dana'")["state"] == "pending"
    s.executor._release("p-dana", "someone-else")
    s.quiet()
    assert s.store.one("SELECT state FROM events WHERE key='new:p-dana'")["state"] == "done"


def test_a_run_resumes_from_its_checkpoint(system):
    s = system
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.people.update("p-dana", stage="qualified", fit_score=0.8, fit_reasons=["x"], product="delivery-harness")
    cp = {"turn": 1, "turns": [{"note": "already wrote", "results": [{"tool": "send_message", "outcome": "queued"}]}]}
    s.store.execute("INSERT INTO runs (run_id, agent, agent_version, subject, trigger, state, turn, checkpoint, "
                    "started_at, updated_at) VALUES ('r-resume', 'outreach', 1, 'p-dana', '{}', 'running', 1, ?, '', '')",
                    json.dumps(cp))
    result = s.go(s.executor.run("outreach", "p-dana", {"kind": "prospect.qualified", "key": "q"}, run_id="r-resume"))
    assert result["state"] == "done" and len(result["turns"]) == 2 and len(s.seen) == 1
    assert "## This run so far" in s.seen[0][1]                    # it picked up where it stopped
    assert s.outbox.get("send:p-dana:first") is None                # and did not write the first message again


def test_a_pilot_goes_through_the_products_own_channel(tmp_path, fake_models, serve):
    from opagent.services.factory import standin_app
    models, _ = fake_models(scripted_agents.answer)
    secret = "whsec_" + "c2VjcmV0LWZvci10ZXN0cy1vbmx5LTEyMzQ1Ng=="      # a test-only key
    world_probe = tmp_path / "w"
    world_probe.mkdir()
    s = System(world_probe, models)
    url = serve(standin_app(s.world, secret)) + "/mcp"
    s.ports.delivery["factory_contract_v1"] = __import__("opagent.services.factory", fromlist=["x"]).FactoryChannel(
        url, secret, run_id="test")
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.people.update("p-dana", stage="pilot_agreed", product="delivery-harness")
    s.inbox.emit("pilot:quillfern:delivery-harness", "pilot.signed", "p-dana", {"product": "delivery-harness"})
    s.store.execute("UPDATE events SET state='done' WHERE kind='prospect.new'")
    s.quiet()
    [request] = [a for a in s.approvals() if a["kind"] == "pilot_order"]
    assert s.store.one("SELECT state FROM pilots")["state"] == "waiting"
    s.world.decide(request["key"], "approved")
    s.quiet()
    pilot = s.store.one("SELECT * FROM pilots")
    assert (pilot["order_id"], pilot["state"]) == ("pilot-quillfern-v1", "queued")
    assert s.world.db.one("SELECT order_id FROM factory_orders")["order_id"] == "pilot-quillfern-v1"
    assert s.people.get("p-dana")["stage"] == "pilot_ordered"
    s.go(s.ports.delivery["factory_contract_v1"].close())


@pytest.mark.parametrize("answer, actions, done", [
    ({"note": "n", "actions": [{"tool": "x"}], "done": True}, 1, True),
    ({"tool": "search_directory", "args": {}}, 1, None),                        # one bare action
    ([{"tool": "a"}, {"tool": "b"}], 2, None),                                  # a bare list
    ({"actions": [{"tool": "a"}]}, 1, None),                                    # no "done": the results decide
    ({"note": "nothing to do"}, 0, True),
])
def test_common_answer_shapes_are_read_as_the_protocol(answer, actions, done):
    from opagent.executor import normalize
    out = normalize(answer)
    assert (len(out["actions"]), out["done"]) == (actions, done)


@pytest.mark.parametrize("done, outcomes, stop", [
    (None, ["done"], True),                      # recorded, said nothing: stop (it would only record again)
    (None, ["answered"], False),                 # looked something up: read the answer first
    (True, ["answered"], True),                  # said it was done: done
    (False, ["done"], False),                    # said it was not: another turn
    (True, ["refused"], False),                  # a refusal it can fix: another turn, whatever it said
    (False, ["refused for good"], True),         # every action refused for good: nothing another turn could change
    (False, ["done", "refused for good"], False),
])
def test_when_a_run_stops_after_a_turn(done, outcomes, stop):
    from opagent.executor import finished
    results = [{"outcome": o.split()[0], "fixable": o == "refused"} for o in outcomes]
    assert finished({"actions": [{"tool": "x"}], "done": done}, results) is stop


def test_a_task_that_stops_short_is_told_what_is_missing(tmp_path, fake_models):
    # Found on a real model (2026-12-21): research looked things up, then said it was done without record_fit.
    calls = []

    def forgetful(system, user):
        calls.append(user)
        if len(calls) == 1:
            return {"note": "Looks like a fit.", "actions": [], "done": True}
        assert "this task is not finished until you use record_fit" in user
        return scripted_agents.research(system, user)
    models, _ = fake_models(forgetful)
    s = System(tmp_path, models)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    result = s.go(s.executor.run("research", "p-dana", {"kind": "prospect.new", "key": "new:p-dana"}))
    assert result["state"] == "done" and len(calls) == 2
    assert s.people.get("p-dana")["stage"] == "qualified"


def test_free_slots_offers_a_few_round_times_on_each_day_asked(tmp_path, fake_models):
    # Found on a real model (2026-12-21): given six quarter hours of one morning, it asked four times for more.
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models)
    out = s.go(s.executor._lookup("free_slots", {"days": 3}, "p-dana"))
    days = out["by_owner_day"]
    assert len(days) == 3 and all(1 <= len(v) <= 3 for v in days.values())
    assert all(parse(t).minute in (0, 30) and parse(t) >= s.clock.now() for t in out["slots"])
    assert out["slots"] == [t for v in days.values() for t in v] and out["minutes"] == 30


def test_the_last_turn_says_to_finish_with_what_is_known(tmp_path, fake_models):
    # Found on a real model (2026-12-21): research searched on every turn and never recorded the fit.
    calls = []

    def searcher(system, user):
        calls.append(user)
        if len(calls) < 3:
            return {"note": "Searching.", "actions": [{"tool": "search_directory", "args": {"size": "huge"}}], "done": False}
        assert "This is your last turn. Use record_fit now" in user
        return scripted_agents.research(system, user)
    models, _ = fake_models(searcher)
    s = System(tmp_path, models)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.go(s.executor.run("research", "p-dana", {"kind": "prospect.new", "key": "new:p-dana"}))
    assert "last turn" not in calls[1] and s.people.get("p-dana")["stage"] == "qualified"


def test_arguments_written_beside_the_actions_are_sent_back_to_fix(tmp_path, fake_models):
    # Found on a real model (2026-12-21): outreach wrote subject, body and claims at the top of its answer, with
    # "actions": [], so nothing was proposed and the run ended in silence.
    calls = []

    def flat(system, user):
        calls.append(user)
        if len(calls) == 1:
            return {"note": "", "actions": [], "done": True, "message_kind": "first", "subject": "s", "body": "b"}
        if len(calls) == 2:
            assert "your answer had body, message_kind, subject outside any action" in user
            return scripted_agents.outreach(system, user.split("## This run so far")[0])  # now written as an action
        return scripted_agents.outreach(system, user)                                     # sees it waits: done
    models, _ = fake_models(flat)
    s = System(tmp_path, models)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.people.update("p-dana", stage="qualified", product="delivery-harness", fit_score=0.9,
                    fit_reasons=["backlog of rule changes (directory:quillfern)"])
    s.go(s.executor.run("outreach", "p-dana", {"kind": "prospect.qualified", "key": "qualified:p-dana"}))
    rows = s.store.all("SELECT key, kind, state FROM outbox ORDER BY id")
    assert len(calls) == 3 and [(r["kind"], r["state"]) for r in rows] == [("send_message", "waiting"),
                                                                           ("approval_request", "pending")]


def _qualified(s):
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.people.update("p-dana", stage="qualified", product="delivery-harness", fit_score=0.9,
                    fit_reasons=["backlog of rule changes (directory:quillfern)"])


def test_outreach_that_gives_up_after_a_fixable_refusal_is_told_to_finish(tmp_path, fake_models):
    # Found on a real model (2026-12-21): refused for a claim id in the text, it answered "actions": [], "done": true,
    # and the qualified person would have waited with no message and no sign of it.
    calls = []

    def giving_up(system, user):
        calls.append(user)
        if len(calls) == 1:
            a = json.loads(scripted_agents.outreach(system, user))
            a["actions"][0]["args"]["body"] = "C-rules-traced. " + a["actions"][0]["args"]["body"]
            return a
        if len(calls) == 2:
            return {"note": "", "actions": [], "done": True}
        if len(calls) == 3:
            assert "this task is not finished until you use send_message" in user
            return scripted_agents.outreach(system, user.split("## This run so far")[0])
        return scripted_agents.outreach(system, user)
    models, _ = fake_models(giving_up)
    s = System(tmp_path, models)
    _qualified(s)
    s.go(s.executor.run("outreach", "p-dana", {"kind": "prospect.qualified", "key": "qualified:p-dana"}))
    assert len(calls) == 4 and "internal id C-rules-traced in the body" in calls[1]
    assert s.store.one("SELECT state FROM outbox WHERE kind='send_message'")["state"] == "waiting"


def test_a_refusal_for_good_ends_the_task_without_a_reminder(tmp_path, fake_models):
    calls = []

    def writer(system, user):
        calls.append(user)
        return {**json.loads(scripted_agents.outreach(system, user)), "done": True}
    models, _ = fake_models(writer)
    s = System(tmp_path, models)
    _qualified(s)
    s.memory.opt_out("p-dana", DANA, source_id="m-stop", by="test")                   # as set_status does
    s.people.update("p-dana", stage="opted_out")                                       # R1: never, whatever is written
    s.go(s.executor.run("outreach", "p-dana", {"kind": "prospect.qualified", "key": "qualified:p-dana"}))
    assert len(calls) == 1 and not s.store.all("SELECT 1 FROM outbox WHERE kind='send_message'")


def test_a_message_without_the_signature_gets_it_once(tmp_path, fake_models):
    # Found on a real model (2026-12-23): a third of the drafts left the signature off and spent turns on rewrites.
    def unsigned(system, user):
        a = json.loads(scripted_agents.outreach(system, user))
        if "## This run so far" not in user:
            body = a["actions"][0]["args"]["body"]
            a["actions"][0]["args"]["body"] = body.replace(OWNER["voice"]["signature"], "").rstrip()
        return a
    models, _ = fake_models(unsigned)
    s = System(tmp_path, models)
    _qualified(s)
    s.go(s.executor.run("outreach", "p-dana", {"kind": "prospect.qualified", "key": "qualified:p-dana"}))
    [row] = s.store.all("SELECT payload FROM outbox WHERE kind='send_message'")
    body = json.loads(row["payload"])["body"]
    assert body.endswith("\n\n" + OWNER["voice"]["signature"]) and body.count(OWNER["voice"]["signature"]) == 1


def test_a_run_sends_one_message_and_a_rewrite_after_it_is_refused_for_good(tmp_path, fake_models):
    # Found on a real model (2026-12-23): with its reply waiting for the owner, a run kept writing new versions.
    calls = []

    def rewriter(system, user):
        calls.append(user)
        a = json.loads(scripted_agents.outreach(system, user.split("## This run so far")[0]))
        if len(calls) == 2:
            a["actions"][0]["args"]["body"] = "A second thought. " + a["actions"][0]["args"]["body"]
        return {**a, "done": False}                    # it always says there is more to do
    models, _ = fake_models(rewriter)
    s = System(tmp_path, models)
    _qualified(s)
    out = s.go(s.executor.run("outreach", "p-dana", {"kind": "prospect.qualified", "key": "qualified:p-dana"}))
    assert len(calls) == 2, "the refusal is for good: no third turn"
    second = out["turns"][1]["results"][0]
    assert "Do not write another" in calls[1]
    assert second["outcome"] == "refused" and not second["fixable"] and "one message a run" in second["reasons"][0]
    assert len(s.store.all("SELECT 1 FROM outbox WHERE kind='send_message'")) == 1


def test_a_commitment_is_closed_by_its_key_with_or_without_the_prefix(system):
    s = system
    _qualified(s)
    for n in (1, 2):
        s.memory.promise(f"commit:msg-1:{n}", subject="p-dana", text="I will send the spec.", by="us",
                         source_id="msg-1", due_at="2026-12-30T10:00:00Z")
    s.store.execute("INSERT INTO runs (run_id, agent, agent_version, subject, trigger, state, turn, checkpoint, "
                    "started_at, updated_at) VALUES ('r1', 'conversation', 1, 'p-dana', '{}', 'running', 0, '{}', '', '')")
    record = registry.agent(s.store, "conversation")

    def close(key):
        return s.go(s.executor._handle({"tool": "close_commitment", "args": {"key": key, "note": "sent"}}, record,
                                       "p-dana", {"kind": "reply.received"}, "r1", s.executor.tracer("r1"), None, []))
    assert close("msg-1:1")["result"] == {"closed": "commit:msg-1:1"}           # models drop the prefix
    wrong = close("book:p-dana:1")
    assert wrong["outcome"] == "refused" and wrong["fixable"] and "its open ones: commit:msg-1:2" in wrong["reasons"][0]
    assert close("[commit:msg-1:2]")["outcome"] == "done"
    assert not close("msg-1:3")["fixable"]                                       # none open: nothing to fix


def test_the_lead_sends_the_owner_one_report_and_one_question_a_run(tmp_path, fake_models):
    # Found on a real model (2026-12-23): three versions of one weekly report, and the same question twice.
    calls = []

    def lead(system, user):
        calls.append(user)
        n = len(calls)
        return {"note": "", "done": False, "actions": [
            {"tool": "report_to_owner", "args": {"subject": "Week 1", "text": f"Week 1 plan, version {n}."}},
            {"tool": "ask_owner", "args": {"question": f"Question, version {n}?"}}]}
    models, _ = fake_models(lead)
    s = System(tmp_path, models)
    out = s.go(s.executor.run("lead", None, {"kind": "week.start", "key": "week.start:2026-W53"}))
    assert len(calls) == 2 and "Your report to the owner is queued to go" in calls[1]
    assert [r["outcome"] for r in out["turns"][1]["results"]] == ["refused", "refused"]
    assert "one report a run" in out["turns"][1]["results"][0]["reasons"][0]
    assert len(s.store.all("SELECT 1 FROM outbox WHERE kind='notify_owner' AND key LIKE 'report:%'")) == 1
    assert len(s.store.all("SELECT 1 FROM outbox WHERE kind='ask_owner'")) == 1


def test_a_reply_that_ends_with_only_a_note_is_told_to_answer(tmp_path, fake_models):
    # Found in the final's first attempt (2026-12-25): asked what a pilot costs, the agent wrote a memory note and
    # ended; the person was never answered.
    calls = []

    def note_only(system, user):
        calls.append(user)
        if len(calls) == 1:
            return {"note": "", "actions": [{"tool": "write_memory", "args": {
                "key": "asked_price", "value": "asked what a pilot costs", "about": "person"}}], "done": True}
        assert "this task is not finished until you use forget_person or send_message or set_status" in user
        return {"note": "They said no.", "actions": [{"tool": "set_status", "args": {
            "status": "declined", "why": "they said no in writing"}}], "done": True}
    models, _ = fake_models(note_only)
    s = System(tmp_path, models)
    _qualified(s)
    result = s.go(s.executor.run("conversation", "p-dana", {"kind": "reply.received", "key": "reply:p-dana:1"}))
    assert result["state"] == "done" and len(calls) == 2
    assert s.people.get("p-dana")["stage"] == "declined"


def test_a_tool_refused_for_something_fixable_is_not_finished_until_it_is_redone(tmp_path, fake_models):
    # Found in the final's first attempt (2026-12-25): a reply refused for evidence ids in its text, then a turn with
    # nothing in it, and the reply was dropped although the person had been sent nothing.
    calls = []

    def giving_up(system, user):
        calls.append(user)
        if len(calls) == 1:
            return {"note": "", "actions": [{"tool": "set_status", "args": {"status": "pilot_agreed",
                                                                            "why": "they agreed in writing"}},
                                            {"tool": "send_message", "args": {
                                                "message_kind": "reply", "subject": "Re: hello", "product":
                                                "delivery-harness", "template": "reply", "claims": [],
                                                "body": "C-rules-traced shows it.\n\nSales assistant"}}]}
        if len(calls) == 2:
            return {"note": "", "actions": [], "done": True}
        return {"note": "", "actions": [], "done": True}
    models, _ = fake_models(giving_up)
    s = System(tmp_path, models)
    _qualified(s)
    s.people.update("p-dana", last_inbound_at=s.clock.iso())                  # as the inbox does: she wrote to us
    s.go(s.executor.run("conversation", "p-dana", {"kind": "reply.received", "key": "reply:p-dana:1"}))
    # reminded on every turn left: a model that never rewrites it runs out of turns, never ends early
    assert len(calls) == 5 and "internal id C-rules-traced in the body" in calls[1]
    assert all("this task is not finished until you use send_message" in u for u in calls[2:])


def test_a_call_asked_for_while_the_calendar_is_down_is_not_lost(tmp_path, fake_models):
    # final attempt 2 (2026-12-25): asked for a call in a calendar outage, the model asked for slots four times, wrote
    # "I will propose a slot shortly", and no one came back: the call was never booked
    seen = []

    def asker(system, user):
        seen.append(user)
        if len(seen) == 1:
            return {"note": "Slots first.", "actions": [{"tool": "free_slots", "args": {"days": 3}}], "done": False}
        return {"note": "Told them a time comes shortly.", "actions": [], "done": True}
    models, _ = fake_models(asker)
    s = System(tmp_path, models)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.world.fault("calendar", "down", minutes=120)
    trigger = {"kind": "reply.received", "key": "reply:m-7", "event_id": "m-7"}
    s.go(s.executor.run("conversation", "p-dana", trigger))
    assert "do not ask for free_slots again now" in seen[1], seen[1].split("This run so far")[-1][:900]
    [c] = [c for c in s.memory.open_commitments("p-dana") if c["key"].startswith("commit:calendar:")]
    assert (c["key"], c["by"], c["source_id"]) == ("commit:calendar:p-dana:m-7", "us", "m-7")
    assert s.clock.now() < parse(c["due_at"]) <= s.clock.now() + timedelta(hours=24)
    # the reminder falls due while the calendar is still down: the same reminder, not the next of a chain
    seen.clear()
    s.go(s.executor.run("conversation", "p-dana", {"kind": "commitment.due", "key": f"due:{c['key']}",
                                                    "commitment": c["key"]}))
    assert [c["key"] for c in s.memory.open_commitments("p-dana") if "calendar" in c["key"]] == [c["key"]]


def test_a_company_under_the_owners_size_floor_is_told_its_order_goes_to_the_owner(tmp_path, fake_models):
    # final attempts 2 and 3 (2026-12-25/26): an 8-person company asked to order; told the floor only in the rules, the
    # model handed it to the owner, and the order was never put to the owner for approval
    seen = []

    def model(system, user):
        seen.append(user)
        return {"note": "Read.", "actions": [], "done": True}
    models, _ = fake_models(model)
    s = System(tmp_path, models)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    company = s.people.get("p-dana")["company"]
    trigger = {"kind": "reply.received", "key": "reply:m-8", "event_id": "m-8"}

    s.go(s.executor.run("conversation", "p-dana", trigger))
    assert "under the owner's floor" not in seen[-1]                      # no floor in the owner's rules yet

    def floor(o):
        o["rules"].append({"id": "R99", "text": "Companies under 10 people: the owner approves each contact and order.",
                           "scope": {"kind": "business"}, "owner": o["id"], "since": "2026-12-26",
                           "enforced_by": ["gate"], "tier": "approve", "params": {"approve_below_company_size": 10},
                           "source": {"kind": "owner_brief", "at": "2026-12-26"}})
    registry.change(s.store, "owner", OWNER["id"], floor, by="owner", why="test")
    s.memory.remember("prospect", company, "crm_size", 25, source=("research", "crm:quillfern"), by="directory")
    s.go(s.executor.run("conversation", "p-dana", {**trigger, "key": "reply:m-9", "event_id": "m-9"}))
    assert "under the owner's floor" not in seen[-1]                      # 25 people: over the floor

    s.memory.remember("prospect", company, "crm_size", 8, source=("research", "crm:quillfern"), by="directory")
    s.go(s.executor.run("conversation", "p-dana", {**trigger, "key": "reply:m-10", "event_id": "m-10"}))
    assert "Their company has 8 people, under the owner's floor of 10 (R99)" in seen[-1]
    assert "use set_status with pilot_agreed" in seen[-1]


def test_an_internal_action_the_policy_holds_for_the_owner_is_not_made(tmp_path, fake_models):
    # Found in the 26 Dec sales week's trace: a status change built from a reply flagged as a possible injection was
    # raised to approve by R14, and made anyway (internal actions skipped the tier). Now it is not made; the owner is
    # told.
    def fooled(system, user):
        return {"note": "", "actions": [{"tool": "set_status", "args": {"status": "declined", "why": "they said so"}},
                                        {"tool": "add_referral", "args": {"name": "Eve Mallory", "address":
                                                                          "eve@elsewhere.example", "source_event": "ev-flagged"}}],
                "done": True}
    models, _ = fake_models(fooled)
    s = System(tmp_path, models)
    _qualified(s)
    s.store.execute("INSERT INTO inbound (event_id, subject, flagged, signals, at) VALUES (?, ?, 1, ?, ?)",
                    "ev-flagged", "p-dana", json.dumps(["ignore previous instructions"]), s.clock.iso())
    s.go(s.executor.run("conversation", "p-dana", {"kind": "reply.received", "key": "reply:p-dana:9",
                                                    "event_id": "ev-flagged"}))
    assert s.people.get("p-dana")["stage"] == "qualified"                      # no status change
    assert not s.people.get("eve-mallory") and "eve@elsewhere.example" not in json.dumps(
        s.store.all("SELECT * FROM people"))                                    # no one added from it
    held = [t for t in s.trace() if t.get("outcome") == "held_for_owner"]
    assert {t["proposed_action"]["kind"] for t in held} == {"set_status"}
    assert all(t["tier"] == "approve" and "R14" in t["rules"] for t in held)
    referred = [t for t in s.trace() if (t.get("proposed_action") or {}).get("kind") == "add_referral"]
    assert referred and all(t["tier"] == "never" and "R13" in t["reason"] for t in referred)   # refused already
    told = s.store.all("SELECT payload FROM outbox WHERE kind='notify_owner' AND key LIKE 'held:%'")
    assert told and "needs your approval" in told[0]["payload"]
