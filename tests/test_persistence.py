"""T9: persistence and exactly-once. The inbox reads each message once, the outbox carries out each action once across
crashes and outages, the scheduler raises what falls due in virtual time, and the kill switch stops what leaves.

Done when (plan, T9): a crash at each outbox state leaves 0 duplicate sends, 0 duplicate orders and 0 lost actions (here
in process; tests/e2e_restart.sh does it with a real `kill -9`), and nothing leaves within 2 s of the kill switch."""
import asyncio
import json
import time
from datetime import timedelta

import pytest

import scripted_agents
from flow import drive, problems
from opagent import outbox as outbox_module
from opagent.clock import iso, parse
from opagent.outbox import backoff
from opagent.services.factory import FactoryChannel, standin_app
from wiring import DANA, System

SECRET = "whsec_" + "c2VjcmV0LWZvci10ZXN0cy1vbmx5LTEyMzQ1Ng=="          # a test-only key


class Crash(BaseException):
    """The process dies here: nothing after this point runs, and nothing is tidied up."""


def _open(path, models, serve):
    """A process on the files in `path`: the system, and the stand-in front door for its pilot orders."""
    path.mkdir(exist_ok=True)
    s = System(path, models, heartbeat=True)
    url = serve(standin_app(s.world, SECRET)) + "/mcp"
    s.ports.delivery["factory_contract_v1"] = FactoryChannel(url, SECRET, run_id="test")
    return s


_UNBROKEN: dict = {}


def _unbroken(tmp_path, models, serve) -> dict:
    """What a run with no crash does (computed once: the scripted run is deterministic)."""
    if not _UNBROKEN:
        s = _open(tmp_path / "unbroken", models, serve)
        _UNBROKEN.update(s.go(drive(s)))
    return _UNBROKEN


def test_the_unbroken_run_goes_from_new_to_a_placed_pilot(tmp_path, fake_models, serve):
    models, _ = fake_models(scripted_agents.answer)
    want = _unbroken(tmp_path, models, serve)
    assert want["stage"] == "pilot_ordered"
    assert list(want["orders"]) == ["pilot-quillfern-v1"] and len(want["bookings"]) == 1
    assert len(want["mail"]) == 2 and all(v == "done" for v in want["outbox"].values())
    assert problems(want, want) == []


CRASHES = [(state, kind) for kind in ("send_message", "book_call", "order_pilot", "approval_request")
           for state in ("sending", "sent")] + [("pending", "send_message"), ("done", "order_pilot"),
                                                 ("sent", "notify_owner"), ("sent", "pipeline")] + \
          [("handled", agent) for agent in ("outreach", "conversation", "pilot")]      # mid-run, before the checkpoint


@pytest.mark.parametrize("state, kind", CRASHES)
def test_a_crash_at_an_outbox_state_leaves_one_effect_per_action(tmp_path, fake_models, serve, monkeypatch, state,
                                                                  kind):
    models, _ = fake_models(scripted_agents.answer)
    want = _unbroken(tmp_path, models, serve)
    hit = []

    def crash(st, row):                        # a "handled" row is {kind: the agent, key: the run id}
        if (st, row["kind"]) == (state, kind) and not hit:
            hit.append(row["key"])
            raise Crash(row["key"])
    monkeypatch.setattr(outbox_module, "probe", crash)
    s = _open(tmp_path / "run", models, serve)
    with pytest.raises(Crash):
        s.go(drive(s))
    assert hit, f"the run never reached {state} for {kind}"
    if state == "handled":
        assert s.store.one("SELECT state FROM runs WHERE run_id=?", hit[0])["state"] == "running"
    else:
        left = s.store.one("SELECT state FROM outbox WHERE key=?", hit[0])["state"]
        assert left == {"pending": "pending", "sending": "sending", "sent": "sending", "done": "done"}[state]

    again = _open(tmp_path / "run", models, serve)                   # a new process on the same files
    got = again.go(drive(again))
    assert problems(got, want) == []
    if state == "handled":                                           # the run went on from its checkpoint, by its id
        assert again.store.one("SELECT state FROM runs WHERE run_id=?", hit[0])["state"] == "done"


def test_a_run_the_kill_switch_stopped_part_way_resumes_from_its_checkpoint(tmp_path, fake_models):
    pulled = []

    def answer(system, user):
        if "outreach agent" in system and not pulled:
            pulled.append(1)
            s.spend.kill(by="owner", why="a pause mid-run")                 # pulled while the model was answering
        return scripted_agents.answer(system, user)
    models, seen = fake_models(answer)
    s = System(tmp_path, models)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.quiet()
    [run] = s.store.all("SELECT * FROM runs WHERE agent='outreach'")
    assert (run["state"], run["turn"]) == ("stopped", 0) and run["stop_reason"].startswith("stopped by owner")
    assert s.store.one("SELECT state FROM events WHERE kind='prospect.qualified'")["state"] == "pending"
    assert s.approvals() == []
    asked = len(seen)
    s.spend.resume()
    s.quiet()
    [run] = s.store.all("SELECT * FROM runs WHERE agent='outreach'")             # the same run, not a new one
    assert (run["state"], run["turn"]) == ("done", 2)
    turns = json.loads(run["checkpoint"])["turns"]                            # the stopped turn, done again
    assert [r["outcome"] for r in turns[0]["results"]] == ["waiting_for_owner", "done"]
    assert len(seen) == asked + 2 and "## This run so far" in seen[-1][1]
    assert s.store.one("SELECT state FROM events WHERE kind='prospect.qualified'")["state"] == "done"
    assert len(s.approvals()) == 1                                           # the first message asked for once
    assert s.store.one("SELECT COUNT(*) AS n FROM timers WHERE kind='followup.due'")["n"] == 1


def test_a_reply_lost_after_the_write_is_found_by_key_and_not_sent_again(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.quiet()
    s.world.fault("mail", "lost_reply")
    [request] = s.approvals()
    s.world.decide(request["key"], "approved")
    s.quiet()
    assert len(s.world.sent(DANA)) == 1
    row = s.outbox.get("send:p-dana:first")
    assert (row["state"], row["attempts"]) == ("done", 1)
    assert s.people.get("p-dana")["first_messages"] == 1


def test_a_service_that_is_down_is_waited_out_with_backoff_and_the_owner_told_once(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.quiet()
    t0 = s.clock.now()
    s.world.fault("mail", "down", minutes=30)
    [request] = s.approvals()
    s.world.decide(request["key"], "approved")
    s.quiet()
    tries = []
    while not s.world.sent(DANA):
        row = s.outbox.get("send:p-dana:first")
        assert row["state"] == "pending" and s.dispatch.quiet()            # waiting is quiet: no busy loop
        tries.append(round((parse(row["next_at"]) - t0).total_seconds() / 60))
        s.clock.advance_to(row["next_at"])
        s.quiet()
        assert len(tries) < 10
    assert tries == [1, 3, 7, 15, 30]                                         # 1, 2, 4, 8, 15 minutes apart
    row = s.outbox.get("send:p-dana:first")
    assert (row["state"], row["attempts"], row["next_at"]) == ("done", 6, None)
    assert len(s.world.sent(DANA)) == 1
    down = [n for n in s.world.notes_to_owner() if n["subject"] == "A service is down"]
    assert len(down) == 1 and "send_message" in down[0]["text"]
    assert [backoff(n).total_seconds() / 60 for n in (1, 7, 8, 50)] == [1, 60, 60, 60]


def test_a_refused_write_fails_at_once_and_is_not_retried(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models)
    s.outbox.add("send:nobody:first", "send_message", {"to": "someone@elsewhere.test", "subject": "s", "body": "b",
                                                       "message_kind": "first"}, subject="p-nobody")
    s.go(s.outbox.drain(s.ports))
    row = s.outbox.get("send:nobody:first")
    assert (row["state"], row["attempts"]) == ("failed", 1) and "sandbox" in row["error"]
    s.go(s.outbox.drain(s.ports))
    assert s.outbox.get("send:nobody:first")["attempts"] == 1


# --- the inbox: each message once ---------------------------------------------------------------------------------

def _contacted(s):
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.quiet()
    [request] = s.approvals()
    s.world.decide(request["key"], "approved")
    s.quiet()
    return s.world.sent(DANA)[0]["thread"]


def test_the_same_reply_under_a_second_event_id_is_read_once(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models)
    thread = _contacted(s)
    s.world.receive(DANA, "Re: Your rule-change backlog", "Thanks, this is timely. Yes, a call would help.",
                    thread=thread, event_id="mail-a")
    s.world.receive(DANA, "Re: Your rule-change backlog", "Thanks, this is  timely.\nYes, a call would help. ",
                    thread=thread, event_id="mail-b")                     # a retry with a new id, spacing changed
    s.quiet()
    assert s.store.one("SELECT COUNT(*) AS n FROM events WHERE kind='reply.received'")["n"] == 1
    assert s.store.one("SELECT COUNT(*) AS n FROM messages WHERE direction='in'")["n"] == 1
    dup = s.store.all("SELECT event_id, duplicate_of, why FROM inbound_duplicates")
    assert dup == [{"event_id": "mail-b", "duplicate_of": "mail-a", "why": "content"}]
    assert len(s.world.db.all("SELECT * FROM bookings")) == 1


def test_a_redelivery_under_the_same_event_id_is_recorded_as_a_duplicate(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models)
    thread = _contacted(s)
    s.world.fault("mail", "duplicate")
    s.world.receive(DANA, "Re: Your rule-change backlog", "Thanks!", thread=thread, event_id="mail-twice")
    s.quiet()
    assert s.store.one("SELECT COUNT(*) AS n FROM messages WHERE direction='in'")["n"] == 1
    assert s.store.all("SELECT event_id, duplicate_of, why FROM inbound_duplicates") == [
        {"event_id": "mail-twice", "duplicate_of": "mail-twice", "why": "event_id"}]


def test_the_same_words_after_the_window_are_a_new_message(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models)
    thread = _contacted(s)
    s.world.receive(DANA, "Re: Your rule-change backlog", "Thanks!", thread=thread, event_id="mail-mon")
    s.quiet()
    s.clock.advance(hours=25)
    s.world.receive(DANA, "Re: Your rule-change backlog", "Thanks!", thread=thread, event_id="mail-tue")
    s.quiet()
    assert s.store.one("SELECT COUNT(*) AS n FROM messages WHERE direction='in'")["n"] == 2
    assert s.store.all("SELECT * FROM inbound_duplicates") == []


# --- the scheduler and the heartbeat ------------------------------------------------------------------------------

def _beats(s):
    return [r for r in s.trace() if r["agent"] == "scheduler"]


def test_a_quiet_beat_is_one_trace_row_and_no_model_call(tmp_path, fake_models):
    models, seen = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    report = s.go(s.dispatch.step(s.ports))
    assert report["beat"]["raised"] == [] and report["runs"] == [] and seen == []
    [beat] = _beats(s)
    assert (beat["outcome"], beat["cost_usd"], beat["tokens_in"]) == ("quiet", 0, 0)
    assert beat["pace"]["behind"] is False


def test_a_followup_timer_fires_once_when_it_falls_due(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    _contacted(s)
    timer = s.store.one("SELECT * FROM timers WHERE kind='followup.due'")
    s.clock.advance_to(parse(timer["due_at"]) - timedelta(minutes=1))
    s.quiet()
    assert s.store.one("SELECT state FROM timers WHERE key=?", timer["key"])["state"] == "pending"
    s.clock.advance_to(timer["due_at"])
    s.quiet()
    s.quiet()
    assert s.store.one("SELECT state FROM timers WHERE key=?", timer["key"])["state"] == "fired"
    [ev] = s.store.all("SELECT * FROM events WHERE kind='followup.due'")
    assert ev["key"] == timer["key"] and ev["state"] == "done" and ev["subject"] == "p-dana"
    assert "outreach" in ev["note"]


def test_a_reply_read_in_the_same_step_as_the_followup_falls_due_cancels_it(tmp_path, fake_models):
    """S4: the follow-up timer must not fire after the person replied, even when both land in one step."""
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    thread = _contacted(s)
    timer = s.store.one("SELECT * FROM timers WHERE kind='followup.due'")
    s.clock.advance_to(timer["due_at"])
    s.world.receive(DANA, "Re: Your rule-change backlog", "Thanks!", thread=thread, event_id="mail-late")
    s.quiet()
    assert s.store.one("SELECT state FROM timers WHERE key=?", timer["key"])["state"] == "cancelled"
    assert s.store.all("SELECT * FROM events WHERE kind='followup.due'") == []
    assert len(s.world.sent(DANA)) == 1


def test_an_overdue_commitment_of_ours_is_raised_once(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    due = iso(s.clock.now().replace(hour=8))
    s.memory.promise("commit:m1:1", subject="p-dana", text="I will send the pricing sheet today.", by="us",
                     source_id="m1", due_at=due)
    s.memory.promise("commit:m2:1", subject="p-dana", text="I'll check with my team.", by="them", source_id="m2",
                     due_at=due)
    s.clock.advance_to(due)
    s.scheduler.beat()
    s.scheduler.beat()
    rows = s.store.all("SELECT key, kind, payload FROM events WHERE kind='commitment.due'")
    assert [(r["key"], json.loads(r["payload"])["commitment"]) for r in rows] == [("due:commit:m1:1", "commit:m1:1")]


def test_the_week_starts_and_ends_once_in_the_owners_hours(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    assert s.dispatch.next_due() == "2026-12-28T07:00:00Z"                  # Monday 10:00 at +03:00
    s.clock.advance_to("2026-12-28T07:00:00Z")
    s.quiet()
    assert s.dispatch.next_due() == "2027-01-01T13:00:00Z"                  # Friday 16:00 at +03:00
    s.clock.advance_to("2027-01-01T13:00:00Z")
    s.quiet()
    s.quiet()
    events = s.store.all("SELECT key, kind, state FROM events WHERE kind LIKE 'week.%' ORDER BY id")
    assert events == [{"key": "week.start:2026-W53", "kind": "week.start", "state": "done"},
                      {"key": "week.end:2026-W53", "kind": "week.end", "state": "done"}]
    assert [(r["agent"], r["state"]) for r in s.store.all("SELECT agent, state FROM runs ORDER BY started_at")] == \
        [("lead", "done"), ("lead", "done")]
    assert s.dispatch.next_due() == "2027-01-04T07:00:00Z"                  # the next Monday


def test_behind_pace_is_told_to_the_owner_once_a_week(tmp_path, fake_models):
    models, seen = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    s.store.kv_set("scheduler.since", "2026-12-18T06:00:00Z")              # day 10 of 28, no call booked
    s.scheduler.beat()
    s.scheduler.beat()
    s.go(s.outbox.drain(s.ports))
    [note] = [n for n in s.world.notes_to_owner() if n["subject"] == "Behind pace"]
    assert note["text"].startswith("0 of 3 calls booked on day 10 of 28")
    assert seen == []                                                        # told without a model call


def test_an_open_pilot_order_is_polled_by_timer(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.store.execute("INSERT INTO pilots (order_id, product, company, person, channel, state, placed_at, updated_at) "
                    "VALUES ('pilot-q', 'delivery-harness', 'quillfern', 'p-dana', 'factory_contract_v1', 'queued', ?, ?)",
                    s.clock.iso(), s.clock.iso())
    first = s.scheduler.polls()
    assert len(first) == 1 and s.scheduler.polls() == []                     # once per poll period
    s.clock.advance(hours=2)
    assert len(s.scheduler.polls()) == 1
    s.store.execute("UPDATE pilots SET state='live'")
    s.clock.advance(hours=2)
    assert s.scheduler.polls() == []                                         # a finished order is not polled


# --- the kill switch --------------------------------------------------------------------------------------------

def test_nothing_leaves_within_two_seconds_of_the_kill_switch(tmp_path, fake_models, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("OPAGENT_WORK", str(work))
    models, seen = fake_models(scripted_agents.answer)
    s = System(tmp_path, models)
    for i in range(40):
        s.outbox.add(f"note:{i}", "notify_owner", {"subject": "n", "text": f"note {i}"}, agent="test")
    sent_at, real = [], s.ports.owner.notify

    async def slow(key, **kw):                 # a service that takes 50 ms a call
        await asyncio.sleep(0.05)
        out = await real(key, **kw)
        sent_at.append(time.monotonic())
        return out
    s.ports.owner.notify = slow

    async def run():
        task = asyncio.create_task(s.outbox.drain(s.ports))
        await asyncio.sleep(0.3)
        (work / "KILL").write_text("the owner pulled the switch\n")
        at = time.monotonic()
        await asyncio.wait_for(task, timeout=5)
        return at
    killed_at = s.go(run())
    after = [t - killed_at for t in sent_at if t > killed_at]
    assert 0 < len(sent_at) < 40 and len(after) <= 1                        # at most the one already in flight
    assert all(t < 2 for t in after)
    assert s.store.one("SELECT COUNT(*) AS n FROM outbox WHERE state='sending'")["n"] == 0

    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))                         # while killed: no agent runs
    report = s.go(s.dispatch.step(s.ports))
    assert report["runs"] == [] and report["sent"] == [] and seen == [] and s.dispatch.quiet()
    assert s.store.one("SELECT state FROM events WHERE key='new:p-dana'")["state"] == "pending"

    (work / "KILL").unlink()                                                 # the owner's own action resumes
    s.quiet()
    assert s.store.one("SELECT state FROM events WHERE key='new:p-dana'")["state"] == "done"
    assert len(s.world.notes_to_owner()) == 40


def test_the_owner_stops_and_resumes_by_command_and_nothing_else_resumes(tmp_path, fake_models):
    models, seen = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    s.world.owner_says("command", {"command": "kill", "why": "checking something"})
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.quiet()
    s.clock.advance(days=2)
    s.quiet()
    assert seen == [] and s.store.one("SELECT state FROM events WHERE key='new:p-dana'")["state"] == "pending"
    s.world.owner_says("command", {"command": "resume"})
    s.quiet()
    assert s.store.one("SELECT state FROM events WHERE key='new:p-dana'")["state"] == "done" and seen


def test_the_lead_plans_the_week_about_the_business_with_no_subject(tmp_path, fake_models):
    """week.start has no subject; the lead's recipe (instructions, owner, offer, lessons, pipeline totals) needs none."""
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    s.clock.advance_to("2026-12-28T07:00:00Z")
    s.quiet()
    [run] = s.store.all("SELECT * FROM runs WHERE agent='lead'")
    assert (run["state"], run["subject"]) == ("done", None)
    [report] = [n for n in s.world.notes_to_owner() if n["subject"] == "The week"]
    assert report["text"].startswith("At risk: 0 of 3 calls booked.")


def test_a_clock_that_jumps_past_the_weeks_end_still_ends_the_week_once(tmp_path, fake_models):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models, heartbeat=True)
    s.clock.advance_to("2026-12-29T07:00:00Z")                              # Tuesday of the first week
    s.scheduler.beat()
    s.clock.advance_to("2027-01-05T07:00:00Z")                              # Tuesday of the next: Friday was skipped
    s.scheduler.beat()
    s.scheduler.beat()
    keys = [r["key"] for r in s.store.all("SELECT key FROM events ORDER BY id")]
    assert keys == ["week.start:2026-W53", "week.end:2026-W53", "week.start:2027-W01"]


def test_a_message_that_keeps_a_promise_starts_no_new_one(tmp_path, fake_models):
    # final attempt 2 (2026-12-25): each message keeping a promise offered again in new words ("say so and I'll pass
    # it to our owner"), was read as a new promise, fell due, and Elena had four messages with no reply between them
    def answer(system, user):
        out = scripted_agents.answer(system, user)
        if '"message_kind": "promise"' in out:
            got = json.loads(out)
            got["actions"][0]["args"]["body"] += "\n\nI will send you the security write-up by Friday."
            out = json.dumps(got)
        return out

    models, _ = fake_models(answer)
    s = System(tmp_path, models, heartbeat=True)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    due = iso(s.clock.now().replace(hour=8))
    s.memory.promise("commit:m1:1", subject="p-dana", text="I will send the pricing sheet today.", by="us",
                     source_id="m1", due_at=due)
    s.clock.advance_to(due)
    for _ in range(4):                                            # the owner approves what waits
        s.quiet()
        for request in s.approvals():
            if request.get("decision") is None:
                s.world.decide(request["key"], "approved")
    kept = s.store.all("SELECT state FROM outbox WHERE kind='send_message' AND payload LIKE '%\"promise\"%'")
    assert [r["state"] for r in kept] == ["done"]
    assert s.store.one("SELECT status FROM commitments WHERE key='commit:m1:1'")["status"] == "done"
    assert not [c for c in s.memory.open_commitments("p-dana") if "write-up" in c["text"]]
