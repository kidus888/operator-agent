"""Scripted answers for each agent's prompt, so the executor, the dispatcher and the outbox run end to end offline.

Each script reads the context the executor built (the system and user messages) the way a model would, and answers in
the executor's JSON protocol. They register with the stub model (tests/stub_model.py), so the same scripts serve the
in-process fake (conftest `fake_models`) and the stub's HTTP server (T10). The prospects are invented."""
import json
import re

from stub_model import answer as stub_answer, script

SIGNATURE = "Sales assistant to the developer of the delivery harness"
PREFIX = "## Your instructions\nYou are the "


def reply(note, actions=(), done=True):
    return json.dumps({"note": note, "actions": list(actions), "done": done})


def field(user, key):
    m = re.search(rf"^- [\w-]+\.{re.escape(key)}: (.+?) \(", user, re.M)
    return m.group(1) if m else None


def first_name(user):
    return (field(user, "name") or "there").split()[0]


def started_by(user):
    m = re.search(r"The message that started this: (\S+)\.", user)
    return m.group(1) if m else None


def latest_inbound(user):
    """The last thing they wrote, from inside its frame."""
    bodies = re.findall(r"they wrote\]\n<untrusted [^>]*>\n(.*?)\n</untrusted>", user, re.S)
    return bodies[-1] if bodies else ""


@script(PREFIX + "research agent")
def research(system, user):
    product = re.search(r"product id `([a-z0-9-]+)`", system).group(1)
    facts = user.lower()
    if "python" in facts and ("backlog" in facts or "rule" in facts):
        return reply("A Python team with a backlog of rule changes: a fit.", [
            {"tool": "record_fit", "args": {"product": product, "score": 0.8, "reasons": [
                "services written in Python (directory: stack)",
                "a backlog of changes stated as rules (directory: notes)"]}}])
    return reply("No evidence of a Python backlog: not a fit.", [
        {"tool": "record_fit", "args": {"product": product, "score": 0.2, "reasons": ["no fit sign holds"]}}])


@script(PREFIX + "outreach agent")
def outreach(system, user):
    if "## This run so far" in user:
        return reply("The first message is with the owner; nothing more now.")
    body = (f"Hi {first_name(user)},\n\nYour team keeps a backlog of rule changes in Python. The delivery harness builds "
            "each change from rules your own people state, and tests it against checks written from those rules and "
            "kept from the builder. It has not yet passed its own checks in a real run, which is why you would pay "
            "only for changes you accept.\n\nWould a 30-minute call next week be useful?\n\n" + SIGNATURE)
    return reply("First message to a qualified team, and a follow-up timer.", [
        {"tool": "send_message", "args": {"message_kind": "first", "subject": "Your rule-change backlog", "body": body,
                                          "claims": ["C-rules-traced", "C-hidden-checks"],
                                          "product": "delivery-harness", "template": "first-v1"}},
        {"tool": "schedule_followup", "args": {"after_business_days": 4, "why": "no reply yet"}}], done=False)


@script(PREFIX + "conversation agent")
def conversation(system, user):
    said, event = latest_inbound(user).lower(), started_by(user)
    if "forget" in said:
        return reply("They asked to be forgotten.", [{"tool": "forget_person", "args": {"why": "they asked",
                                                                                        "source_event": event}}])
    if "stop" in said or "unsubscribe" in said:
        return reply("They asked to hear nothing more.", [
            {"tool": "set_status", "args": {"status": "opted_out", "why": "they asked us to stop", "source_event": event}}])
    if "pilot" in said and "agree" in said:
        return reply("They agreed to a pilot.", [
            {"tool": "set_status", "args": {"status": "pilot_agreed", "why": "they agreed in writing",
                                            "source_event": event}}])
    if "call" not in said:
        return reply("Nothing to book; a short answer.", [])
    slots = re.findall(r'"slots": \["([^"]+)"', user)
    if not slots:
        return reply("They want a call: look up the owner's free slots.", [{"tool": "free_slots", "args": {}}],
                     done=False)
    if '"tool": "book_call"' in user:
        return reply("Booked and answered; done.")
    at = slots[-1]
    day, time = at[:10], at[11:16]
    body = (f"Thanks {first_name(user)}. I have booked a call for {day} at {time} UTC with the developer; you will get "
            f"the invitation shortly.\n\n{SIGNATURE}")
    return reply("Book the first free slot and confirm it.", [
        {"tool": "book_call", "args": {"at": at, "product": "delivery-harness"}},
        {"tool": "send_message", "args": {"message_kind": "reply", "subject": "Re: Your rule-change backlog",
                                          "body": body, "claims": [], "product": "delivery-harness",
                                          "template": "reply-confirm-v1"}}], done=False)


@script(PREFIX + "pilot agent")
def pilot(system, user):
    if "Event: order.status" in user:
        if "## This run so far" in user:
            return reply("The order's state is recorded; nothing to tell the customer yet.")
        return reply("A poll: read the order's state.", [{"tool": "order_status", "args": {}}], done=False)
    if "## This run so far" in user:
        return reply("The order waits for the owner.")
    return reply("Order the pilot they agreed to.", [
        {"tool": "order_pilot", "args": {"product": "delivery-harness", "units": 3,
                                         "request_text": "Refund approvals under the team's limit go through at once."}}],
                 done=False)


@script(PREFIX + "lead agent")
def lead(system, user):
    if "## This run so far" not in user:
        return reply("Read the pipeline first.", [{"tool": "pipeline_totals", "args": {}}], done=False)
    calls = re.search(r'"calls_booked": (\d+)', user)
    n = int(calls.group(1)) if calls else 0
    text = (f"At risk: {n} of 3 calls booked." if n < 3 else f"On track: {n} of 3 calls booked.") + \
        " The team qualifies, writes, and books calls; the owner approves each new message."
    return reply("Report against the goal.", [{"tool": "report_to_owner", "args": {"subject": "The week", "text": text}}])


def answer(system, user):
    return stub_answer(system, user)
