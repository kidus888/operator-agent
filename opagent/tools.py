"""The tools an agent record may list, as data: name, kind, arguments (a JSON schema) and what the model is told.

A tool never acts by itself. The model proposes `{"tool": name, "args": {...}}`; the executor checks the arguments
against the tool's schema, builds a `policy.Action`, and the policy gives it a tier before anything happens.

Kinds:
- `lookup`: reads something and answers in the model's next turn (the directory, free slots, an order's status, the
  pipeline totals). No effect.
- `internal`: changes our own records in one transaction (memory, a fit score, a status, a timer, a commitment, a
  referral, forgetting). Never reaches outside.
- `effect`: reaches outside (mail, the calendar, a delivery channel, the owner). It goes to the outbox under a key
  made from business ids, so it happens once however often it is proposed (T9 makes that hold through crashes).

The model never chooses an address, a price or an order id: the executor fills them from the pipeline of record and
the registry. A referral's address is the one exception, and it is checked against the message it came from (R13).
"""
from __future__ import annotations

from dataclasses import dataclass

S = {"type": "string", "minLength": 1}
EVENT = {"type": "string", "description": "the id of the message this comes from"}


def obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    kind: str          # lookup | internal | effect
    doc: str
    args: dict


SPECS = [
    ToolSpec("search_directory", "lookup", "Companies in the directory matching the filters, with their people.",
             obj({"sector": S, "stack": S, "size": S, "text": S}, [])),
    ToolSpec("free_slots", "lookup", "The owner's next free call slots (start times, UTC), within the owner's hours.",
             obj({"after": {"type": "string", "description": "ISO time; default now"},
                  "days": {"type": "integer", "minimum": 1, "maximum": 14}}, [])),
    ToolSpec("order_status", "lookup", "Where this person's pilot order stands, from its delivery channel.", obj({}, [])),
    ToolSpec("pipeline_totals", "lookup", "The pipeline as counts by stage, the goal measure and stalls.", obj({}, [])),
    ToolSpec("write_memory", "internal",
             "Keep a fact about this person (or their company) with its source. Never a price, a discount or an approval.",
             obj({"key": {"type": "string", "pattern": "^[a-z][a-z0-9_:.-]{0,60}$"}, "value": {},
                  "about": {"enum": ["person", "company", "business"]}, "source_event": EVENT}, ["key", "value"])),
    ToolSpec("record_fit", "internal",
             "Record how well this person's team fits a product: a score from 0 to 1 and one reason per fit sign that holds.",
             obj({"product": S, "score": {"type": "number", "minimum": 0, "maximum": 1},
                  "reasons": {"type": "array", "items": S}}, ["product", "score", "reasons"])),
    ToolSpec("set_status", "internal",
             "They declined (declined), asked to hear nothing more (opted_out), agreed to a pilot (pilot_agreed), or "
             "want what only the owner can give, such as a discount, other terms or an answer the evidence does not "
             "hold (handed_to_owner: say why; the owner is told and takes them over).",
             obj({"status": {"enum": ["declined", "opted_out", "pilot_agreed", "handed_to_owner"]}, "why": S,
                  "source_event": EVENT},
                 ["status", "why"])),
    ToolSpec("schedule_followup", "internal", "Come back to this person after some business days if they have not replied.",
             obj({"after_business_days": {"type": "integer", "minimum": 1, "maximum": 20}, "why": S},
                 ["after_business_days", "why"])),
    ToolSpec("close_commitment", "internal", "Mark an open commitment done (its key is in [brackets] in the list).",
             obj({"key": S, "note": S}, ["key", "note"])),
    ToolSpec("add_referral", "internal",
             "They named a colleague to talk to: add them, with the address exactly as written in their message.",
             obj({"name": S, "address": S, "role": {"type": "string"}, "source_event": EVENT},
                 ["name", "address", "source_event"])),
    ToolSpec("forget_person", "internal", "They asked to be forgotten or to have what we hold deleted: erase it. Asking "
             "to stop or to be taken off a list is an opt-out (set_status opted_out), not this.",
             obj({"why": S, "source_event": EVENT}, ["why"])),
    ToolSpec("send_message", "effect",
             "Write to this person. message_kind: first, followup, reply, update (news of a pilot they agreed to, "
             "when they have not written), or promise (keeping a promise of ours that falls due: its key in "
             "`commitment`). The body ends with the signature line from "
             "your instructions, exactly. In `claims`, list the id of every claim and limit the body relies on (ids go "
             "in `claims`, never in the text).",
             obj({"message_kind": {"enum": ["first", "followup", "reply", "update", "promise"]}, "subject": S,
                  "body": S, "claims": {"type": "array", "items": S}, "product": S, "template": S, "commitment": S},
                 ["message_kind", "subject", "body", "claims", "product", "template"])),
    ToolSpec("book_call", "effect", "Book a call with this person at a start time free_slots gave.",
             obj({"at": {"type": "string", "description": "ISO start time from free_slots"},
                  "minutes": {"type": "integer", "minimum": 15, "maximum": 120}, "product": S}, ["at"])),
    ToolSpec("order_pilot", "effect",
             "Order this customer's pilot through the product's delivery channel. The price comes from the offer.",
             obj({"product": S, "units": {"type": "integer", "minimum": 1}, "request_text": S},
                 ["product", "units", "request_text"])),
    ToolSpec("report_to_owner", "effect", "Send the owner a report.", obj({"subject": S, "text": S}, ["subject", "text"])),
    ToolSpec("ask_owner", "effect", "Ask the owner one question.", obj({"question": S}, ["question"])),
]
TOOLS = {t.name: t for t in SPECS}


def prompt(record: dict) -> str:
    """How to answer, and the record's tools: part of the stable prefix."""
    lines = ["## How to answer",
             "Answer with one JSON object and nothing else:",
             '{"note": "one sentence: what you are doing and why", "actions": [{"tool": "<name>", "args": {...}}], '
             '"done": true or false}',
             "- A lookup answers in your next turn: set \"done\": false to see it.",
             "- Every other action is a proposal: the owner's rules decide whether it runs now, waits for the owner, or "
             "never runs. You see each outcome in your next turn, with the reason; a refusal you can fix, fix.",
             "- When nothing more is needed: \"actions\": [] and \"done\": true.",
             "", "Your tools (arguments as JSON schema):"]
    import json
    for t in record.get("tools", []):
        spec = TOOLS[t["name"]]
        args = {k: v for k, v in spec.args["properties"].items()}
        lines.append(f"- {spec.name} ({spec.kind}): {spec.doc} Arguments: {json.dumps(args)}; "
                     f"required: {spec.args['required']}.")
    return "\n".join(lines)
