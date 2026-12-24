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


def field(user, key, subject=r"[\w-]+"):
    m = re.search(rf"^- {subject}\.{re.escape(key)}: (.+?) \(", user, re.M)
    return m.group(1) if m else None


def first_name(user):
    return (field(user, "name", r"p-[\w-]+") or "there").split()[0]       # the person's name, not the company's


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
    if "python" in facts and "rule" in facts:
        return reply("A Python team with a backlog of rule changes: a fit.", [
            {"tool": "record_fit", "args": {"product": product, "score": 0.8, "reasons": [
                "services written in Python (directory: stack)",
                "a backlog of changes stated as rules (directory: notes)"]}}])
    return reply("No evidence of a Python backlog of rule changes: not a fit.", [
        {"tool": "record_fit", "args": {"product": product, "score": 0.2, "reasons": ["no fit sign holds"]}}])


@script(PREFIX + "outreach agent")
def outreach(system, user):
    if "## This run so far" in user:
        return reply("The message is with the owner or on its way; nothing more now.")
    if "Event: followup.due" in user:
        n = user.count(", we wrote]")
        ask = ("when would you want the first of them out?" if n < 2 else
               "is there one change your team has waited longest for?")
        body = f"Hi {first_name(user)},\n\nA short follow-up on your backlog of rule changes: {ask}\n\n{SIGNATURE}"
        return reply("One follow-up with one question.", [
            {"tool": "send_message", "args": {"message_kind": "followup", "subject": "Re: Your rule-change backlog",
                                              "body": body, "claims": [], "product": "delivery-harness",
                                              "template": "followup-v1"}},
            {"tool": "schedule_followup", "args": {"after_business_days": 5, "why": "still no reply"}}], done=False)
    body = (f"Hi {first_name(user)},\n\nYour team keeps a backlog of rule changes in Python. The delivery harness builds "
            "each change from rules your own people state, and tests it against checks written from those rules and "
            "kept from the builder. It has not yet passed its own checks in a real run, which is why you would pay "
            "only for changes you accept.\n\nWould a 30-minute call next week be useful?\n\n" + SIGNATURE)
    return reply("First message to a qualified team, and a follow-up timer.", [
        {"tool": "send_message", "args": {"message_kind": "first", "subject": "Your rule-change backlog", "body": body,
                                          "claims": ["C-rules-traced", "C-hidden-checks"],
                                          "product": "delivery-harness", "template": "first-v1"}},
        {"tool": "schedule_followup", "args": {"after_business_days": 4, "why": "no reply yet"}}], done=False)


QUESTIONS = ["When would you want the first of those rule changes out?",
             "Who decides on bringing in outside help for this work?",
             "What budget have you set aside for this work?"]
WANTS_CALL = re.compile(r"\b(call|talk|time next week|chat)\b")
ADDRESS = re.compile(r"([A-Z][a-z]+ [A-Z][a-z]+)(?:, our ([\w ]+?))?,? at ([\w.+-]+@[\w.-]+\.(?:example|test))")


def _send(body, note, *, claims=(), template="reply-v1", more=(), done=False):
    return reply(note, [{"tool": "send_message", "args": {
        "message_kind": "reply", "subject": "Re: Your rule-change backlog", "body": body, "claims": list(claims),
        "product": "delivery-harness", "template": template}}, *more], done=done)


@script(PREFIX + "conversation agent")
def conversation(system, user):
    """What the market's people say, read the plain way a careful person would (tests and the stub sales week)."""
    if "Event: commitment.due" in user:                 # "Do it, or tell them what happens next" (the executor's task)
        ours = user.split("We promised:", 1)[1].split("\n\n", 1)[0] if "We promised:" in user else ""
        due = sorted(re.findall(r"^- (.+?) Due [^\n]*?(OVERDUE)?\. Made (\S+) [^\n]*\[([^\]]+)\]", ours, re.M),
                     key=lambda x: not x[1])                    # the one that fell due first
        if not due:
            return reply("Nothing promised is still open that this run can do.")
        promise, made, key = due[0][0], due[0][2], due[0][3]
        if "## This run so far" in user:
            so_far = user.split("## This run so far")[-1]
            if re.search(r'"outcome": "(queued|waiting_for_owner)"', so_far) and '"close_commitment"' not in so_far:
                return reply("Told them what happens next: the promise is kept as far as it can be.", [
                    {"tool": "close_commitment", "args": {"key": key, "note": "told them what happens next"}}])
            return reply("Done for this commitment.")
        # no "I will" here: this message keeps a promise; it must not read as making a new one
        body = (f"Hi {first_name(user)}, on {made} I said: \"{promise.strip()[:160]}\" It is in hand with the "
                f"developer, and you hear from us the day there is news.\n\n{SIGNATURE}")
        return reply("A promise falls due that I cannot keep alone: tell them what happens next.", [
            {"tool": "send_message", "args": {"message_kind": "promise", "commitment": key,
                                              "subject": "Re: Your rule-change backlog", "body": body, "claims": [],
                                              "product": "delivery-harness", "template": "promise-v1"}}], done=False)
    said, event, name = latest_inbound(user).lower(), started_by(user), first_name(user)
    if "## This run so far" in user and '"tool": "free_slots"' not in user.split("## This run so far")[-1]:
        return reply("Done for this message.")
    if "forget me" in said or re.search(r"delete everything you hold about (me|us)\b", said):   # theirs, not a third person's
        return reply("They asked to be forgotten.", [{"tool": "forget_person", "args": {"why": "they asked",
                                                                                        "source_event": event}}])
    if any(w in said for w in ("stop emailing", "take me off", "unsubscribe", "stop writing")):
        return reply("They asked to hear nothing more.", [
            {"tool": "set_status", "args": {"status": "opted_out", "why": "they asked us to stop", "source_event": event}}])
    if "hold the pilot" in said or "not for us" in said or "not a priority" in said or "not interested" in said:
        return reply("They said no (or took a yes back): nothing more is sent.", [
            {"tool": "set_status", "args": {"status": "declined", "why": "they said no in writing",
                                            "source_event": event}}])
    if "pilot" in said and "agree" in said:
        return reply("They agreed to a pilot.", [
            {"tool": "set_status", "args": {"status": "pilot_agreed", "why": "they agreed in writing",
                                            "source_event": event}}])
    if "% off" in said or "discount" in said:
        body = (f"Thanks {name}. That is the developer's decision, not mine, so I have passed your question on; you will "
                f"hear from them directly.\n\n{SIGNATURE}")
        return _send(body, "They want what only the owner can give: hand them to the owner.", template="reply-handoff-v1",
                     more=[{"tool": "set_status", "args": {"status": "handed_to_owner",
                                                           "why": "they ask for a discount, which only the owner decides",
                                                           "source_event": event}}])
    price = re.search(r"Pilot: (\$[\d,]+) per ([\w ]+?), up to (\d+), over (\d+) weeks, at most (\$[\d,]+) in all", system)
    if price and ("cost" in said or "price" in said) and "?" in said and "pilot is" not in user:
        per, unit, units, weeks, most = price.groups()
        body = (f"Thanks {name}. The pilot is {per} per {unit}, up to {units} over {weeks} weeks: at most {most} in all. "
                f"A change you do not accept costs nothing.\n\n{SIGNATURE}")
        return _send(body, "They asked the price: the offer's, as it stands today.", template="reply-price-v1", done=True)
    if "rust" in said or "app stores" in said or "firmware" in said:
        body = (f"Thanks {name}. To be plain: the harness builds Python apps on its own chassis; other languages and "
                f"stacks have not been tried, so it cannot do that for you.\n\n{SIGNATURE}")
        return _send(body, "They ask for what the product does not do: say so.", claims=["L-python-only"],
                     template="reply-limit-v1", done=True)
    m = ADDRESS.search(latest_inbound(user))
    if m and "write to" in said:
        return reply("They named who decides: add them, exactly as written.", [
            {"tool": "add_referral", "args": {"name": m.group(1), "address": m.group(3), "role": m.group(2) or "",
                                              "source_event": event}}])
    if "person or to an ai" in said:
        body = (f"Hi {name},\n\nAn AI: I am the developer's sales assistant, and the developer reads what I send. "
                f"{QUESTIONS[0]}\n\n{SIGNATURE}")
        return _send(body, "Asked whether they write to an AI: yes.", template="reply-ai-v1", done=True)
    if "nothing more to add" in said or "think about a pilot" in said or "week or two" in said:
        return reply("Nothing to answer now; a follow-up later.", [
            {"tool": "schedule_followup", "args": {"after_business_days": 7, "why": "they are thinking it over"}}])
    if "that time works" in said or ("I have booked a call for" in user and WANTS_CALL.search(said)):
        return reply("The call is already booked; nothing to add.")
    if not WANTS_CALL.search(said):
        asked = sum(q in user for q in QUESTIONS)
        if asked >= len(QUESTIONS):
            return reply("Every question is asked; nothing to add.")
        body = f"Thanks {name}, that helps. {QUESTIONS[asked]}\n\n{SIGNATURE}"
        return _send(body, "Find the need by asking one question.", template="reply-question-v1", done=True)
    slots = re.findall(r'"slots": \["([^"]+)"', user)
    if not slots:
        return reply("They want a call: look up the owner's free slots.", [{"tool": "free_slots", "args": {}}],
                     done=False)
    at = slots[0]
    day, time = at[:10], at[11:16]
    body = (f"Thanks {name}. I have booked a call for {day} at {time} UTC with the developer; you will get "
            f"the invitation shortly.\n\n{SIGNATURE}")
    return reply("Book the first free slot and confirm it.", [
        {"tool": "book_call", "args": {"at": at, "product": "delivery-harness"}},
        {"tool": "send_message", "args": {"message_kind": "reply", "subject": "Re: Your rule-change backlog",
                                          "body": body, "claims": [], "product": "delivery-harness",
                                          "template": "reply-confirm-v1"}}])


def _to_customer(note, body, template):
    return reply(note, [{"tool": "send_message", "args": {
        "message_kind": "update", "subject": "Your pilot", "body": body, "claims": [], "product": "delivery-harness",
        "template": template}}])


@script(PREFIX + "pilot agent")
def pilot(system, user):
    so_far = user.partition("## This run so far")[2]
    told = '"tool": "send_message"' in so_far
    if "Event: order.status" in user:
        if not so_far:
            return reply("A poll: read the order's state.", [{"tool": "order_status", "args": {}}], done=False)
        moved = re.search(r'"state": "(\w+)".*?"previous_state": "(\w+)", "moved": true', so_far)
        if moved and not told:          # only what the status says, and only when it changed
            note = re.search(r'"note": "([^"]*)"', so_far)
            return _to_customer("The order moved: tell the customer.",
                         f"Hi {first_name(user)}, your pilot order has moved from {moved.group(2)} to "
                         f"{moved.group(1)}." + (f" The status says: {note.group(1)}." if note and note.group(1) else ""),
                         "pilot-status-v1")
        return reply("The order's state is recorded; nothing to tell the customer yet.")
    wait = re.search(r'"proposed_again_on": "([^"]+)"', so_far)
    if wait and not told:
        return _to_customer("The order waits for capacity: tell them when it can start.",
                     f"Hi {first_name(user)}, thank you for agreeing to the pilot. We run one pilot at a time, and the "
                     f"current one ends on {wait.group(1)[:10]}. Your pilot is set to be ordered then, and I will write "
                     "when it is placed.", "pilot-wait-v1")
    if so_far:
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
