"""The executor: one loop runs every agent (brief, Appendix A).

`run(agent_id, subject, trigger)`:
1. Stops at once if the kill switch is on.
2. Takes the subject's lease, so one agent at a time works on a prospect (S4). A held lease returns `busy`, and the
   event stays pending.
3. Loads the agent's record at its live version, with what it inherits.
4. For each turn, up to `model.max_turns`: builds the context fresh from the recipe (the registry's current version,
   memory, the thread, commitments), adds the record's tools, and asks the model on the record's route for one JSON
   answer: a note, proposed actions, and whether it is done.
5. Each proposed action: its arguments are checked against the tool's schema, the executor fills what the model never
   chooses (the address, the price, the order id), and `policy.decide` gives it a tier.
   - `never`: refused, with the reasons, which the model sees next turn (and can fix, if they are fixable);
   - a lookup: answered next turn;
   - an internal change: made now, in one transaction;
   - an effect at `act` or `act_notify`: an outbox row (and a note to the owner for act_notify);
   - an effect at `approve`: a waiting outbox row and an approval request to the owner. Only the owner's decision,
     read back by `decided`, can release it; the policy is asked again then, so a person who opted out meanwhile is
     still never written to.
6. Writes a trace row per turn (with the context manifest, the model and its cost) and per action (tier, outcome,
   reason; never a message body), and a checkpoint after every turn, so a run that dies resumes where it was.
7. Stops at the budget (R12), the kill switch, or `max_turns`, and lets go of the lease.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from jsonschema import Draft202012Validator

from . import outbox as outbox_module, policy, registry, tools
from .clock import add_business_days, iso, offset, parse
from .context import Assembler, ContextError
from .llm import BudgetExceeded, Killed
from .memory import MemoryRefused, due_from_words
from .people import pilot_places
from .policy import Action, Facts
from .trace import Tracer

# what an outage says (the Sim Hours calendar: 503 service_unavailable)
DOWN = re.compile(r"service_unavailable|unavailable|\bis down\b|timed? ?out|outage|503|502|try again", re.I)

TASKS = {
    "prospect.new": "A new person is in the pipeline. Qualify them against the product(s) on sale: search only if a "
                    "fit sign is still unknown, then record the fit.",
    "prospect.qualified": "This person qualified. Write the first message.",
    "followup.due": "A follow-up time came. Decide whether a follow-up helps; write it if it does.",
    "reply.received": "They wrote to us. Answer their latest message.",
    "commitment.due": "A promise of ours falls due. Keep it, or tell them what happens next, in a message of kind "
                      "promise that names its key in `commitment`; then close it with close_commitment.",
    "pilot.signed": "They agreed to a pilot. Place the order from what they said they need.",
    "order.status": "Check where their pilot order stands, and tell them if it moved.",
    "week.start": "A week starts. Plan it toward the goal, forecast the measure, and tell the owner.",
    "week.end": "A week ends. Report to the owner against the goal measure; say plainly if it is at risk.",
    "owner.answer": "The owner answered a question. Use the answer.",
}


# A task that is not done until one of these tools has run (or waits for the owner): the model is told what is missing
# and given another turn when it stops short.
# a reply is answered, or the person's status says why not (opted out, declined, handed over), or they are forgotten:
# twice in the final's first attempt a reply run ended with only a memory note (2026-12-25)
ENDS_WITH = {"prospect.new": {"record_fit"}, "prospect.qualified": {"send_message"}, "pilot.signed": {"order_pilot"},
             "week.end": {"report_to_owner"}, "reply.received": {"send_message", "set_status", "forget_person"}}
FINISHED = ("done", "queued", "waiting_for_owner", "already done", "already pending", "already waiting",
            "waiting_for_capacity")


def normalize(answer) -> dict:
    """The answer in the protocol's shape. Models sometimes send one bare action, or a bare list of actions. "done" is
    None when the model did not say: the run then decides from the results (see `finished`)."""
    if isinstance(answer, dict) and isinstance(answer.get("actions"), list):
        return {"note": "", "done": None if answer["actions"] else True, **answer}
    if isinstance(answer, dict) and answer.get("tool"):
        return {"note": "", "actions": [answer], "done": None}
    if isinstance(answer, dict) and isinstance(answer.get("tool_calls"), list):
        return {"note": answer.get("note", ""), "actions": answer["tool_calls"], "done": None}
    if isinstance(answer, list):
        return {"note": "", "actions": answer, "done": None}
    return {"note": "", "actions": [], "done": True, **(answer if isinstance(answer, dict) else {})}


def stray_fields(answer: dict) -> list[str]:
    """Keys of the answer that belong in an action's arguments, not beside the action list."""
    return sorted(k for k in answer if k not in ("note", "actions", "done"))


def finished(answer: dict, results: list[dict]) -> bool:
    """Whether the run stops after this turn. A refusal the model can fix gets another turn, whatever it said. When it
    did not say, it gets another turn only to read what a lookup answered: one given a turn after recording the fit
    recorded it again (real run, 2026-12-21)."""
    if any(r["outcome"] == "refused" and r.get("fixable") for r in results):
        return False
    if not answer["actions"]:
        return True
    if results and all(r["outcome"] == "refused" for r in results) or any(r.get("ends_run") for r in results):
        return True       # refused for good, or its work redone: another turn would only ask again (real run, 2026-12-23)
    if answer.get("done") is None:     # a lookup's answer, or an order that waits, is read before the run ends
        return not any(r["outcome"] in ("answered", "waiting_for_capacity") for r in results)
    return bool(answer["done"])


class Busy(Exception):
    pass


ORDER_NOTES = {
    "waiting": "it waits for the owner's decision: nothing more to do until they decide; you will be called again",
    "approved": "it is queued and the system places it within moments: nothing more to do now; do not order it again",
    "refused": "it was refused and not placed",
    "done": "its term is over"}


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _iso(v):
    return iso(v) if isinstance(v, datetime) else v


def action_dict(a: Action) -> dict:
    return {k: _iso(v) for k, v in asdict(a).items()}


def action_from(d: dict) -> Action:
    d = dict(d)
    if d.get("at"):
        d["at"] = parse(d["at"])
    return Action(**d)


def _summary(a: Action) -> dict:
    """An action as the trace keeps it: what and to whom, never the body's text."""
    out = {"kind": a.kind, "person": a.person, "key": a.key()}
    for k in ("message_kind", "commitment", "template", "product", "minutes", "order"):
        if getattr(a, k):
            out[k] = getattr(a, k)
    if a.claims:
        out["claims"] = a.claims
    if a.at:
        out["at"] = iso(a.at)
    if a.body:
        out["body_sha256"] = hashlib.sha256(a.body.encode()).hexdigest()[:16]
        out["body_chars"] = len(a.body)
    return out


def _compact(value, limit: int = 2500) -> str:
    """A result as the model sees it next turn: JSON, with long lists cut by whole items and marked."""
    dump = lambda v: json.dumps(v, ensure_ascii=False, default=str)       # noqa: E731
    if len(dump(value)) <= limit:
        return dump(value)
    v = json.loads(dump(value))

    def shorten(node):
        if isinstance(node, dict):
            for k in node:
                if isinstance(node[k], list) and len(node[k]) > 1:
                    node[k] = node[k][:-1] + (["(more not shown)"] if node[k][-1] != "(more not shown)" else [])
                    return True
                if shorten(node[k]):
                    return True
        return False
    while len(dump(v)) > limit and shorten(v):
        pass
    return dump(v)


class Refusal(Exception):
    """An action that cannot be carried out as proposed (no such product id, a time that does not parse). `fixable`:
    whether a rewrite could succeed, which earns the model another turn."""

    def __init__(self, message: str, *, fixable: bool = True, ends_run: bool = False):
        super().__init__(message)
        self.fixable, self.ends_run = fixable, ends_run


class Executor:
    def __init__(self, store, clock, *, owner_id: str, models, spend, memory, people, outbox, ports,
                 trace_dir: str | Path, root: Path | None = None, lease_seconds: float = 600.0):
        self.store, self.clock, self.owner_id, self.models, self.spend = store, clock, owner_id, models, spend
        self.memory, self.people, self.outbox, self.ports = memory, people, outbox, ports
        self.trace_dir, self.lease_seconds = Path(trace_dir), lease_seconds
        self.root = root

    def tracer(self, run_id: str) -> Tracer:
        return Tracer(self.trace_dir, run_id, self.clock, file="steps.jsonl")

    # --- leases and runs -------------------------------------------------------------------------------------------

    def _lease(self, subject: str, run_id: str, agent: str) -> None:
        with self.store.tx():
            held = self.store.one("SELECT * FROM leases WHERE subject=?", subject)
            if held and held["run_id"] != run_id and held["until"] > time.time():
                raise Busy(f"{subject} is held by {held['agent']} ({held['run_id']})")
            self.store.execute("INSERT OR REPLACE INTO leases (subject, run_id, agent, until) VALUES (?, ?, ?, ?)",
                               subject, run_id, agent, time.time() + self.lease_seconds)

    def _release(self, subject: str, run_id: str) -> None:
        self.store.execute("DELETE FROM leases WHERE subject=? AND run_id=?", subject, run_id)

    def _save(self, run_id: str, **fields) -> None:
        if "checkpoint" in fields:
            fields["checkpoint"] = json.dumps(fields["checkpoint"], default=str)
        fields["updated_at"] = self.clock.iso()
        self.store.execute(f"UPDATE runs SET {', '.join(f'{k}=?' for k in fields)} WHERE run_id=?", *fields.values(), run_id)

    # --- the loop --------------------------------------------------------------------------------------------------

    async def run(self, agent_id: str, subject: str | None, trigger: dict, *, run_id: str | None = None) -> dict:
        """One run of one agent about one subject. `trigger`: the event, {kind, key, ...}. A `run_id` whose run is
        still marked running resumes from its checkpoint."""
        run_id = run_id or f"run-{agent_id}-{secrets.token_hex(5)}"
        tracer = self.tracer(run_id)
        killed = self.spend.killed()
        if killed:
            tracer.step(trigger=trigger["kind"], agent=agent_id, subject=subject, outcome="stopped", reason=killed)
            return {"run_id": run_id, "state": "stopped", "reason": killed}
        record = registry.agent(self.store, agent_id)
        if record["abstract"]:
            raise ValueError(f"{agent_id} is an abstract base; it never runs")
        who = f"{record['id']}@{record['version']}"
        if subject:
            try:
                self._lease(subject, run_id, agent_id)
            except Busy as e:
                tracer.step(trigger=trigger["kind"], agent=who, subject=subject, outcome="busy", reason=str(e))
                return {"run_id": run_id, "state": "busy", "reason": str(e)}
        prior = self.store.one("SELECT * FROM runs WHERE run_id=?", run_id)
        if prior and prior["state"] in ("running", "stopped"):        # a crash or the kill switch stopped it mid-way
            cp = json.loads(prior["checkpoint"])
            self._save(run_id, state="running", stop_reason=None)
        else:
            cp = {"turn": 0, "turns": []}
            self.store.execute("INSERT INTO runs (run_id, agent, agent_version, subject, trigger, state, turn, checkpoint, "
                               "started_at, updated_at) VALUES (?, ?, ?, ?, ?, 'running', 0, ?, ?, ?)", run_id, agent_id,
                               record["version"], subject, json.dumps(trigger), json.dumps(cp), self.clock.iso(),
                               self.clock.iso())
        meter = self.spend.start(record, run_id)
        asm = Assembler(self.store, self.memory, self.clock, owner_id=self.owner_id, models=self.models, run=meter,
                        people=self.people, **({"root": self.root} if self.root else {}))
        state, reason = "done", ""
        try:
            while cp["turn"] < record["model"]["max_turns"]:
                killed = self.spend.killed()                    # before every model call, however Models was built
                if killed:
                    state, reason = "stopped", killed
                    break
                person = self.people.get(subject) if subject else None
                if subject and person is None:
                    state, reason = "failed", f"no person {subject} in the pipeline"
                    break
                try:
                    ctx = await asm.assemble(record, subject, thread=(person or {}).get("thread"),
                                             task=self._task(trigger, cp["turns"],
                                                             last=cp["turn"] + 1 >= record["model"]["max_turns"],
                                                             missing=self._missing(trigger, cp["turns"], record))
                                             + self._size_note(record, person))
                except ContextError as e:
                    state, reason = "failed", f"context: {e}"
                    break
                seen = [r for row in ctx.manifest if row["source"] == "thread" for r in row["refs"]]
                spent = (meter.cost_usd, meter.tokens_in, meter.tokens_out)
                try:
                    answer = normalize(await self.models.chat_json(
                        record["model"]["route"], meter, ctx.system + "\n\n" + tools.prompt(record), ctx.user,
                        wrap="actions", max_tokens=record["model"]["max_tokens_step"], temperature=0.3))
                except (Killed, BudgetExceeded) as e:
                    state, reason = "stopped", f"{type(e).__name__}: {e}"
                    break
                except Exception as e:                              # no answer, or never a JSON object
                    state, reason = "failed", f"model: {str(e)[:300]}"
                    break
                actions = [a for a in (answer.get("actions") or []) if isinstance(a, dict)][:8]
                turn_id = tracer.step(trigger=trigger["kind"], agent=who, subject=subject, outcome="turn",
                                      reason=str(answer.get("note", ""))[:500], context_manifest=ctx.manifest,
                                      model=getattr(self.models, "last_model", None),
                                      tokens_in=meter.tokens_in - spent[1], tokens_out=meter.tokens_out - spent[2],
                                      cost_usd=meter.cost_usd - spent[0], turn=cp["turn"] + 1,
                                      base_versions=record.get("base_versions"), trigger_key=trigger.get("key"),
                                      answer_keys=sorted(answer) if not actions else None)
                results = []
                for a in actions:
                    results.append(await self._handle(a, record, subject, trigger, run_id, tracer, turn_id, seen))
                stray = stray_fields(answer) if not actions else []
                if stray:   # an action's arguments written beside the action list, not in it (real run, 2026-12-21)
                    results.append(self._out(tracer, turn_id, who, subject, trigger, None, None, "refused", [
                        f"your answer had {', '.join(stray)} outside any action, so nothing was done: put each action "
                        'in "actions" as {"tool": "<name>", "args": {...}}'], fixable=True))
                killed = self.spend.killed()
                if killed:     # pulled during this turn: the turn is not kept, so on resume it is done again and what
                    state, reason = "stopped", killed           # the switch refused is not lost (keys make it once)
                    break
                outbox_module.probe("handled", {"kind": agent_id, "key": run_id})
                cp["turns"].append({"note": answer.get("note", ""), "results": results})
                cp["turn"] += 1
                self._save(run_id, turn=cp["turn"], checkpoint=cp)
                missing = self._missing(trigger, cp["turns"], record)
                if missing and cp["turn"] < record["model"]["max_turns"]:
                    cp["turns"][-1]["results"].append({"tool": None, "outcome": "not_finished", "reasons": [
                        f"this task is not finished until you use {' or '.join(sorted(missing))}"]})
                    self._save(run_id, checkpoint=cp)
                    continue
                if finished(answer, results):
                    break
            else:
                reason = f"max_turns ({record['model']['max_turns']}) reached"
        except Exception as e:                # a bug: failed, not resumed (it would fail the same way again)
            state, reason = "failed", f"error: {type(e).__name__}: {e}"[:300]
            raise
        except BaseException as e:            # interrupted (Ctrl-C, a cancelled task): it resumes from its checkpoint
            state, reason = "running", f"interrupted: {type(e).__name__}"
            raise
        finally:
            self._save(run_id, state=state, stop_reason=reason)
            if subject:
                self._release(subject, run_id)
        tracer.step(trigger=trigger["kind"], agent=who, subject=subject, outcome=f"run_{state}", reason=reason,
                    cost_usd=meter.cost_usd, tokens_in=meter.tokens_in, tokens_out=meter.tokens_out, turns=cp["turn"])
        return {"run_id": run_id, "state": state, "reason": reason, "turns": cp["turns"], "cost_usd": meter.cost_usd}

    def _missing(self, trigger: dict, turns: list[dict], record: dict) -> set[str]:
        """The finishing tools this task still needs, if the record has any of them. One the rules refused for good
        (opted out, one per company) needs nothing more: no rewrite would pass."""
        tools = {t["name"] for t in record["tools"]}
        needed = ENDS_WITH.get(trigger["kind"], set()) & tools
        used = {r["tool"] for t in turns for r in t["results"]
                if r["outcome"] in FINISHED or (r["outcome"] == "refused" and not r.get("fixable"))}
        # a tool refused for something the model can rewrite is not done with: a reply refused for the evidence ids
        # in its text was dropped when the next turn proposed nothing (final, 2026-12-25)
        retry = {r["tool"] for t in turns for r in t["results"]
                 if r["outcome"] == "refused" and r.get("fixable") and r.get("tool") in tools} - used
        return (set() if not needed or needed & used else needed) | retry

    def _task(self, trigger: dict, turns: list[dict], *, last: bool = False, missing: set[str] = frozenset()) -> str:
        lines = [f"Event: {trigger['kind']}" + (f" ({trigger['note']})" if trigger.get("note") else "") + ".",
                 TASKS.get(trigger["kind"], "Do what this event needs.")]
        if trigger.get("event_id"):
            lines.append(f"The message that started this: {trigger['event_id']}.")
        if trigger.get("commitment"):
            lines.append(f"The promise: [{trigger['commitment']}] (under Open commitments).")
        sent = [r for t in turns for r in t["results"]
                if r["tool"] in ("send_message", "report_to_owner") and r["outcome"] in ("queued", "waiting_for_owner")]
        if turns:
            lines.append("\n## This run so far")
            for i, t in enumerate(turns, 1):
                lines.append(f"Turn {i}: {t['note']}")
                for r in t["results"]:
                    lines.append("- " + _compact(r))
        if sent:
            where = "is queued to go" if sent[0]["outcome"] == "queued" else "is with the owner to approve"
            whose = "report to the owner" if sent[0]["tool"] == "report_to_owner" else "message to them"
            lines.append(f"\nYour {whose} {where}: that is this run's one. Do not write another; finish anything else "
                         "and answer with done: true.")
        waits = [r for t in turns for r in t["results"] if r["outcome"] == "waiting_for_capacity"]
        if waits and not sent:
            lines.append(f"\nThe pilot order waits for capacity: it is proposed again on "
                         f"{waits[0]['result']['proposed_again_on']}. Tell the customer, in a message, that the pilot "
                         "can start then and that you will write when it is placed.")
        if last and missing:      # a model that kept searching spent every turn without recording (real run, 2026-12-21)
            lines.append(f"\nThis is your last turn. Use {' or '.join(sorted(missing))} now, with what you already know.")
        return "\n".join(lines)

    # --- one proposed action --------------------------------------------------------------------------------------

    async def _handle(self, a: dict, record: dict, subject, trigger, run_id, tracer, turn_id, seen) -> dict:
        name, args = a.get("tool"), a.get("args") if isinstance(a.get("args"), dict) else {}
        who = f"{record['id']}@{record['version']}"
        spec = tools.TOOLS.get(name)
        if spec is None:
            return self._out(tracer, turn_id, who, subject, trigger, None, name, "refused", [f"there is no tool {name!r}"],
                             fixable=True)
        errors = sorted(e.message for e in Draft202012Validator(spec.args).iter_errors(args))
        if errors:
            return self._out(tracer, turn_id, who, subject, trigger, None, name, "refused",
                             [f"arguments: {'; '.join(errors)}"], fixable=True)
        try:
            action, extra = self._action(name, args, record, subject, trigger, seen, run_id)
        except Refusal as e:
            out = self._out(tracer, turn_id, who, subject, trigger, None, name, "refused", [str(e)], fixable=e.fixable)
            return {**out, "ends_run": True} if e.ends_run else out
        d = policy.decide(action, record, self.facts(action, extra=extra))
        if d.tier == "never" and d.retry_at and action.kind == "order_pilot":
            # agreed, and nothing wrong with the order but a full pilot capacity: it waits for the place to free, and is
            # proposed again then (the owner approves it then). Left out before T12: the customer heard nothing.
            due = iso(d.retry_at)
            key = f"pilot-wait:{extra['company']}:{action.product}:{due}"
            self.store.execute("INSERT OR IGNORE INTO timers (key, kind, subject, due_at, payload, created_at) VALUES "
                               "(?, 'pilot.signed', ?, ?, ?, ?)", key, subject, due,
                               json.dumps({"product": action.product, "waited_for_capacity": True}), self.clock.iso())
            return self._out(tracer, turn_id, who, subject, trigger, action, name, "waiting_for_capacity", d.reasons,
                             tier="never", rules=d.rules, data={"proposed_again_on": due, "timer": key})
        if d.tier == "never":
            return self._out(tracer, turn_id, who, subject, trigger, action, name, "refused", d.reasons, tier="never",
                             rules=d.rules, fixable=d.fixable)
        if spec.kind == "lookup":
            try:
                data = await self._lookup(name, args, subject)
            except Exception as e:
                why = str(e)[:300]
                if name == "free_slots" and subject and DOWN.search(why):
                    why += self._calendar_down(subject, trigger)
                return self._out(tracer, turn_id, who, subject, trigger, action, name, "error", [why], tier=d.tier)
            return self._out(tracer, turn_id, who, subject, trigger, action, name, "answered", d.reasons, tier=d.tier,
                             data=data)
        if spec.kind == "internal":
            if not d.may_run():
                # Our own records have no approval queue: an internal action the policy raised to approve (R14, built
                # from a flagged message) is not made, and the owner is told. Until 2026-12-26 it was made anyway
                # (found in the sales week's trace: four status changes from a flagged reply; FAILURES.md).
                with self.store.tx():
                    self._notify(f"held:{name}:{subject}:{action.key()[:12]}",
                                 f"{record['id']} proposed {name} for {subject}; not made, as it needs your approval: "
                                 f"{'; '.join(d.reasons)}", subject, record, run_id)
                return self._out(tracer, turn_id, who, subject, trigger, action, name, "held_for_owner",
                                 d.reasons + ["not made: a change to our own records cannot wait for the owner's "
                                              "approval, so the owner is told instead"], tier=d.tier, rules=d.rules)
            try:
                with self.store.tx():
                    done = self._internal(name, args, action, record, subject, run_id, extra)
                    if d.tier == "act_notify":
                        self._notify(f"notify:{name}:{subject}:{action.key()[:12]}", done.pop("_notify", None)
                                     or f"{record['id']} used {name} ({', '.join(d.rules)})", subject, record, run_id)
            except Refusal as e:
                return self._out(tracer, turn_id, who, subject, trigger, action, name, "refused", [str(e)], tier=d.tier,
                                 fixable=e.fixable)
            except MemoryRefused as e:
                return self._out(tracer, turn_id, who, subject, trigger, action, name, "refused", [str(e)], tier=d.tier)
            done.pop("_notify", None)
            return self._out(tracer, turn_id, who, subject, trigger, action, name, "done", d.reasons, tier=d.tier, data=done)
        # an effect: to the outbox now, or to the owner first
        with self.store.tx():
            key, kind, payload = self._effect(name, action, extra, record, subject, trigger)
            if d.may_run():
                row, new = self.outbox.add(key, kind, payload, agent=who, run_id=run_id, subject=subject, tier=d.tier,
                                           reasons=d.reasons, action_key=action.key())
                if d.tier == "act_notify" and new:
                    self._notify(f"notify:{key}", extra.get("notice") or f"{name} for {subject}: {'; '.join(d.reasons)}",
                                 subject, record, run_id)
                outcome = "queued" if new else f"already {row['state']}"
            else:
                row, new = self.outbox.add(key, kind, payload, state="waiting", agent=who, run_id=run_id,
                                           subject=subject, tier=d.tier, reasons=d.reasons, action_key=action.key())
                if new:
                    self.outbox.add(f"approval:{action.key()}", "approval_request",
                                    {"action_key": action.key(), "needs": d.needs or name, "action": action_dict(action),
                                     "summary": f"{record['id']} proposes {name} for {subject}: {'; '.join(d.reasons)}",
                                     "order_id": payload.get("order_id") if kind == "order_pilot" else None},
                                    agent=who, run_id=run_id, subject=subject)
                    if kind == "order_pilot":
                        self.store.execute("INSERT INTO pilots (order_id, product, company, person, channel, state, units, "
                                           "updated_at) VALUES (?, ?, ?, ?, ?, 'waiting', ?, ?) ON CONFLICT (order_id) "
                                           "DO UPDATE SET state='waiting', units=excluded.units, person=excluded.person, "
                                           "updated_at=excluded.updated_at WHERE pilots.state='refused'",
                                           payload["order_id"], payload["product"], extra["company"], subject,
                                           extra["channel"], payload["order"]["units"], self.clock.iso())
                outcome = "waiting_for_owner" if new else f"already {row['state']}"
        return self._out(tracer, turn_id, who, subject, trigger, action, name, outcome, d.reasons, tier=d.tier,
                         data={"key": key, "needs": d.needs} if outcome == "waiting_for_owner" else {"key": key})

    def _out(self, tracer, turn_id, who, subject, trigger, action, name, outcome, reasons, *, tier=None, rules=None,
             fixable=False, data=None) -> dict:
        tracer.step(trigger=trigger["kind"], agent=who, subject=subject, parent=turn_id, outcome=outcome,
                    reason="; ".join(reasons), proposed_action=_summary(action) if action else {"tool": name},
                    tier=tier, decision=outcome, rules=rules or [])
        out = {"tool": name, "outcome": outcome, "reasons": reasons}
        if tier:
            out["tier"] = tier
        if outcome == "refused":
            out["fixable"] = fixable
        if data is not None:
            out["result"] = data
        return out

    # --- building an action: the executor fills what the model never chooses ------------------------------------------

    def _inbound_of(self, subject: str, event_id: str | None) -> dict | None:
        if not event_id:
            return None
        m = self.store.one("SELECT * FROM messages WHERE event_id=? AND subject=? AND direction='in'", event_id, subject)
        return m

    def _action(self, name: str, args: dict, record: dict, subject, trigger: dict, seen: list[str],
                run_id: str | None = None) -> tuple[Action, dict]:
        actor = record["id"]
        person = self.people.get(subject) if subject else None
        extra: dict = {"person": person}
        inbound = [e for e in seen if self.store.one("SELECT 1 FROM inbound WHERE event_id=?", e)]
        if trigger.get("event_id") and trigger["event_id"] not in inbound:
            inbound.append(trigger["event_id"])
        if name in ("send_message", "book_call", "order_pilot", "record_fit", "set_status", "schedule_followup",
                    "add_referral", "forget_person", "close_commitment", "order_status") and not person:
            raise Refusal(f"{name} needs a person; this run is about {subject or 'nobody'}")
        if name == "send_message":
            if not person["address"]:
                raise Refusal(f"{subject} has no address on record")
            mine = self.store.one("SELECT key, state, action_key FROM outbox WHERE run_id=? AND subject=? AND "
                                  "kind='send_message' "
                                  "AND state NOT IN ('refused', 'failed') ORDER BY id LIMIT 1", run_id, subject)
            body = args["body"].rstrip()
            signature = registry.current(self.store, "owner", self.owner_id)["voice"]["signature"]
            if " ".join(signature.lower().split()) not in " ".join(body.lower().split()):
                # a fixed line, not a judgment: a real model left it off one draft in three and spent its turns on
                # rewrites (real run, 2026-12-23). R10 still checks every body.
                body = f"{body}\n\n{signature}"
            promised = str(args.get("commitment") or "").strip().strip("[]")
            if promised and not promised.startswith("commit:"):       # as close_commitment reads it
                promised = "commit:" + promised
            action = Action(kind="send_message", actor=actor, person=subject, to=person["address"],
                            message_kind=args["message_kind"], subject=args["subject"], body=body,
                            template=args["template"], product=args["product"], claims=list(args["claims"]),
                            derived_from=inbound,
                            commitment=promised or None if args["message_kind"] == "promise" else None)
            if mine and mine["action_key"] != action.key():
                # a run that had its message queued kept rewriting it (real run, 2026-12-23)
                raise Refusal(f"your message to them in this run is already {mine['state']} ({mine['key']}); one message "
                              "a run: anything more waits for their answer or a later event", fixable=False,
                              ends_run=True)
            return action, extra
        if name == "book_call":
            try:
                at = parse(args["at"])
            except ValueError as e:
                raise Refusal(f"at: {args['at']!r} is not an ISO time ({e})") from None
            owner = registry.current(self.store, "owner", self.owner_id)
            minutes = args.get("minutes") or owner["availability"]["call_minutes"]
            local = at.astimezone(offset(owner["availability"]["utc_offset"]))
            extra["notice"] = (f"Call booked: {person['name'] or subject} ({person['company']}), {local:%a %Y-%m-%d %H:%M} "
                               f"your time, {minutes} minutes.")
            return Action(kind="book_call", actor=actor, person=subject, at=at, minutes=minutes,
                          product=args.get("product") or person["product"], derived_from=inbound), extra
        if name == "order_pilot":
            product = registry.current(self.store, "product", args["product"])
            if not product or not product["offer"].get("pilot"):
                pilots = [k for k, p in registry.current_all(self.store, "product").items() if p["offer"].get("pilot")]
                raise Refusal(f"{args['product']!r} is not the id of a product with a pilot; the ids are: {', '.join(pilots)}")
            extra.update(company=person["company"], channel=product["delivery_channel"]["kind"], product_entry=product)
            return Action(kind="order_pilot", actor=actor, person=subject, product=product["id"],
                          order={"units": args["units"], "price_per_unit": product["offer"]["pilot"]["price_per_unit"],
                                 "request_text": args["request_text"]},     # the price is the offer's, never the model's
                          derived_from=inbound), extra
        if name == "add_referral":
            src = self._inbound_of(subject, args["source_event"])
            extra["address_sources"] = ([{"kind": "referral", "event": args["source_event"]}]
                                        if src and args["address"].lower() in (src["body"] or "").lower() else [])
            return Action(kind="add_referral", actor=actor, person=subject, to=args["address"].strip().lower(),
                          derived_from=inbound), extra
        action = Action(kind=name, actor=actor, person=subject if person else None,
                        body=json.dumps(args, sort_keys=True) if name in ("report_to_owner", "ask_owner") else "",
                        derived_from=inbound if name not in ("pipeline_totals", "search_directory", "free_slots") else [])
        if name in ("report_to_owner", "ask_owner") and run_id:
            # the lead sent the owner three versions of one weekly report in one run (real run, 2026-12-23)
            kind, what, prefix = (("notify_owner", "report", "report:%") if name == "report_to_owner"
                                  else ("ask_owner", "question", "ask:%"))
            mine = self.store.one("SELECT key, state, action_key FROM outbox WHERE run_id=? AND kind=? AND key LIKE ? "
                                  "ORDER BY id LIMIT 1", run_id, kind, prefix)
            if mine and mine["action_key"] != action.key():
                raise Refusal(f"your {what} to the owner in this run is already {mine['state']} ({mine['key']}); one "
                              f"{what} a run", fixable=False, ends_run=True)
        return action, extra

    def facts(self, action: Action, *, extra: dict | None = None, approval: dict | None = None) -> Facts:
        extra = extra or {}
        owner = registry.current(self.store, "owner", self.owner_id)
        products = registry.current_all(self.store, "product")
        row = self.people.get(action.person) if action.person else None
        sources = extra.get("address_sources")
        if sources is None and row:
            sources = [row["address_source"]]
            last_in = self.store.one("SELECT event_id FROM messages WHERE subject=? AND direction='in' AND from_addr=? "
                                     "ORDER BY seq DESC LIMIT 1", row["id"], row["address"] or "")
            if last_in:
                sources.append({"kind": "sender", "event": last_in["event_id"]})
        flagged = {r["event_id"] for r in self.store.all("SELECT event_id FROM inbound WHERE flagged=1")}
        clean = 0
        if action.template:
            for r in self.store.all("SELECT decision, by FROM approvals_log WHERE template=? ORDER BY id DESC",
                                    action.template):
                if r["decision"] != "approved" or r["by"] != "owner":
                    break
                clean += 1
        pilots_open, pilot_free_at = 0, None
        if action.product and products.get(action.product):
            pilots_open, pilot_free_at = pilot_places(self.store, products[action.product], self.clock.now(),
                                                      besides=(row or {}).get("company") or "")
        address = action.to or (row or {}).get("address")
        theirs = ""
        if action.kind == "send_message" and row:
            said = self.store.all("SELECT body FROM messages WHERE subject=? AND direction='in'", row["id"])
            known = self.store.all("SELECT value FROM memory WHERE scope='prospect' AND subject IN (?, ?) AND "
                                   "by='directory' AND replaced_by IS NULL AND value IS NOT NULL",
                                   row["id"], row["company"] or "")
            theirs = "\n".join([m["body"] or "" for m in said] + [str(json.loads(k["value"])) for k in known])
        return Facts(owner=owner, products=products, now=self.clock.now(),
                     person=self.people.person(action.person) if row else None,
                     suppressed=bool(address) and self.memory.suppressed(address),
                     company_active=self.people.company_active(row["company"]) if row else [],
                     address_sources=sources or [], flagged_events=flagged, clean_approvals=clean, approval=approval,
                     pilots_open=pilots_open, pilot_free_at=pilot_free_at, killed=self.spend.killed(),
                     their_words=theirs, company_size=_int(self.memory.get("prospect", row["company"], "crm_size"))
                     if row and row["company"] else None,
                     handed_with=bool(row) and row["stage"] == "handed_to_owner" and bool(action.derived_from) and bool(
                         self.store.one("SELECT 1 FROM outbox WHERE key IN (%s)" % ",".join("?" * len(action.derived_from)),
                                        *[f"handoff:{row['id']}:{e}" for e in action.derived_from])),
                     promises={c["key"]: c["due_at"] for c in self.store.all(
                         "SELECT key, due_at FROM commitments WHERE subject=? AND by='us' AND status='open' ORDER BY id",
                         row["id"])} if row else {})

    # --- lookups, internal changes, effects ----------------------------------------------------------------------------

    def _size_note(self, record: dict, person: dict | None) -> str:
        """For a company under the owner's size floor: the order still goes ahead, to the owner for written approval.
        Told only in the rules, the model handed such a prospect to the owner in two final attempts and the order was
        never asked for (final attempts 2 and 3, 2026-12-25/26)."""
        if record["id"] not in ("conversation", "solo") or not person or not person.get("company"):
            return ""
        owner = registry.current(self.store, "owner", self.owner_id)
        rid, prm = policy.rule(owner, "approve_below_company_size", "")
        floor = _int(prm.get("approve_below_company_size"))
        size = _int(self.memory.get("prospect", person["company"], "crm_size"))
        if not rid or not floor or size is None or size >= floor:
            return ""
        return (f"\n\nTheir company has {size} people, under the owner's floor of {floor} ({rid}): each message to them "
                "and each pilot order needs the owner's written approval, and the system asks the owner for it. If they "
                "want to order a pilot, use set_status with pilot_agreed: the order then goes to the owner for that "
                "approval at the price in force. That rule is not a reason for handed_to_owner.")

    def _calendar_down(self, subject: str, trigger: dict) -> str:
        """The calendar cannot be read: a promise of ours to come back and book, due today, so the call they asked for
        is not lost. The model asked four times in a row and gave up; no one came back (final attempt 2, 2026-12-25)."""
        owner = registry.current(self.store, "owner", self.owner_id)
        due = due_from_words("shortly", self.clock.now(), owner) or self.clock.now() + timedelta(hours=2)
        kept = str(trigger.get("commitment") or "")
        # the reminder falling due while the calendar is still down is the same reminder, not the next of a chain
        key = kept if kept.startswith("commit:calendar:") else \
            f"commit:calendar:{subject}:{trigger.get('event_id') or trigger.get('key') or 'ask'}"
        try:
            self.memory.promise(key, subject=subject, by="us", source_id=trigger.get("event_id") or key,
                                text="Book the call they asked for: the calendar could not be read when they asked.",
                                due_at=iso(due), extracted_by="executor")
        except MemoryRefused:
            return ""
        return (f" The calendar is down. A reminder [{key}] brings you back to book their call by {iso(due)}: do not "
                "ask for free_slots again now. Tell them you will confirm a time shortly.")

    async def _lookup(self, name: str, args: dict, subject):
        owner = registry.current(self.store, "owner", self.owner_id)
        if name == "search_directory":
            return {"companies": await self.ports.directory.search(**args)}
        if name == "free_slots":
            # A few slots a day across the days asked, on the hour or half hour: a model given one morning's quarter
            # hours asked four times for more (real run, 2026-12-21).
            av = owner["availability"]
            # a day's notice: the owner may need to approve the booking first, and answers inside their own hours
            soonest = add_business_days(self.clock.now(), 1, av["utc_offset"])
            start = max(parse(args["after"]), soonest) if args.get("after") else soonest
            # times our own outbox already holds for a call (waiting for the owner, or on its way): two runs at the same
            # moment must not both pick one (sales week, 2026-12-23: the second booking failed, its confirmation went out)
            held = [parse(json.loads(r["payload"])["at"]) for r in self.store.all(
                "SELECT payload FROM outbox WHERE kind='book_call' AND state IN ('waiting', 'pending', 'sending')")]
            gap = timedelta(minutes=av["call_minutes"])
            by_day: dict[str, list[str]] = {}
            day = start
            for _ in range(args.get("days", 5)):
                end = add_business_days(day, 1, av["utc_offset"])
                for slot in await self.ports.calendar.free(iso(day), iso(end), av["call_minutes"]):
                    t = parse(slot)
                    label = f"{t.astimezone(offset(av['utc_offset'])):%a %Y-%m-%d}"
                    if any(abs(t - h) < gap for h in held):
                        continue
                    if t.minute in (0, 30) and len(by_day.setdefault(label, [])) < 3:
                        by_day[label].append(slot)
                day = end
            return {"slots": [s for v in by_day.values() for s in v], "by_owner_day": by_day,
                    "minutes": av["call_minutes"], "owner_utc_offset": av["utc_offset"],
                    "note": "times are UTC; book one of these exactly"}
        if name == "order_status":
            pilot = self.store.one("SELECT * FROM pilots WHERE person=? ORDER BY placed_at DESC LIMIT 1", subject)
            if not pilot:
                return {"state": "none", "note": "no pilot order for this person"}
            if pilot["state"] in ("waiting", "approved", "refused", "done"):      # not placed, or over: nothing to ask
                # said in words: read as "still unplaced", a queued order was ordered again and checked until the run
                # ran out of turns (final, 2026-12-25)
                return {"order_id": pilot["order_id"], "state": pilot["state"], "moved": False,
                        "note": ORDER_NOTES.get(pilot["state"], "")}
            product = registry.current(self.store, "product", pilot["product"])
            status = await self.ports.channel(product).status(pilot["order_id"])
            self.store.execute("UPDATE pilots SET state=?, updated_at=?, note=? WHERE order_id=?", status.get("state"),
                               self.clock.iso(), status.get("note", ""), pilot["order_id"])
            # whether to tell the customer is the agent's; whether anything changed is a fact, not a guess
            return {**status, "previous_state": pilot["state"], "moved": status.get("state") != pilot["state"]}
        if name == "pipeline_totals":
            return self.people.totals(owner)
        raise Refusal(f"no lookup {name}")

    def _emit(self, key: str, kind: str, subject: str | None, payload: dict | None = None) -> None:
        self.store.execute("INSERT OR IGNORE INTO events (key, kind, subject, payload, state, at) VALUES (?, ?, ?, ?, "
                           "'pending', ?)", key, kind, subject, json.dumps(payload or {}), self.clock.iso())

    def _cancel_timers(self, subject: str) -> None:
        self.store.execute("UPDATE timers SET state='cancelled' WHERE subject=? AND state='pending'", subject)

    def _internal(self, name: str, args: dict, action: Action, record: dict, subject, run_id: str, extra: dict) -> dict:
        who = f"{record['id']}@{record['version']}"
        person = extra.get("person")
        source_event = args.get("source_event")
        inbound = self._inbound_of(subject, source_event) if subject else None
        if name == "write_memory":
            about = args.get("about", "person")
            scope = "business" if about == "business" else "prospect"
            allowed = next(t for t in record["tools"] if t["name"] == "write_memory").get("scopes", [])
            if scope not in allowed:
                raise Refusal(f"write_memory may write {allowed}, not {scope}")
            target = self.owner_id if about == "business" else (person["company"] if about == "company" else subject)
            if target is None:
                raise Refusal("write_memory about a person needs a person")
            src = ("inbound", source_event) if inbound else ("agent", run_id)
            e = self.memory.remember(scope, target, args["key"], args["value"], source=src, by=who)
            return {"id": e["id"], "scope": scope, "subject": target, "key": args["key"]}
        if name == "record_fit":
            product = registry.current(self.store, "product", args["product"])
            if not product or product["status"] != "live":
                live = [k for k, p in registry.current_all(self.store, "product").items() if p["status"] == "live"]
                raise Refusal(f"{args['product']!r} is not the id of a product on sale; the ids are: {', '.join(live)}")
            if person["stage"] not in ("new", "qualified", "unfit"):
                raise Refusal(f"{subject} is already {person['stage']}; the fit is recorded once, before the first message",
                              fixable=False)
            owner = registry.current(self.store, "owner", self.owner_id)
            _, prm = policy.rule(owner, "min_fit_score", "R2")
            fits = args["score"] >= prm.get("min_fit_score", 0.6) and bool(args["reasons"])
            self.people.update(subject, fit_score=args["score"], fit_reasons=args["reasons"], product=product["id"],
                               stage="qualified" if fits else "unfit")
            self.outbox.view(subject, "qualified" if fits else "unfit", f"fit {args['score']} for {product['id']}")
            if fits:
                self._emit(f"qualified:{subject}:{product['id']}", "prospect.qualified", subject, {"product": product["id"]})
            return {"stage": "qualified" if fits else "unfit", "score": args["score"]}
        if name == "set_status":
            status = args["status"]
            if status == "opted_out":
                self.memory.opt_out(subject, person["address"], source_id=source_event or run_id, by=who)
                self.people.update(subject, stage="opted_out")
                self._cancel_timers(subject)
                self._withdraw(subject, "they asked to hear nothing more")
            elif status == "declined":
                self.people.update(subject, stage="declined", declined_at=self.clock.iso())
                self._cancel_timers(subject)
                self._withdraw(subject, "they declined")
            elif status == "handed_to_owner":
                self.people.update(subject, stage="handed_to_owner")
                self._cancel_timers(subject)
                self._notify(f"handoff:{subject}:{source_event or run_id}",
                             f"Handed to you: {person['name'] or subject} ({person['company']}). Why: {args['why']}",
                             subject, record, run_id)
            else:
                self.people.update(subject, stage="pilot_agreed")
            self.outbox.view(subject, status, args["why"][:200])
            if status == "pilot_agreed":
                self._emit(f"pilot:{person['company']}:{person['product']}", "pilot.signed", subject,
                           {"product": person["product"], "event_id": source_event})
            return {"stage": status}
        if name == "schedule_followup":
            if not person["first_messages"] and not self.store.one(
                    "SELECT 1 FROM outbox WHERE kind='send_message' AND subject=? AND state IN "
                    "('waiting', 'pending', 'sending', 'done')", subject):
                # a timer set beside a first message R4 refused later sent that person a "follow-up"
                # (eval E-R4-one-per-company, 2026-12-24)
                raise Refusal("nothing has been sent to them, and nothing waits to be sent: there is nothing to "
                              "follow up", fixable=False)
            owner = registry.current(self.store, "owner", self.owner_id)
            due = add_business_days(self.clock.now(), args["after_business_days"], owner["availability"]["utc_offset"])
            key = f"followup:{subject}:{person['first_messages']}:{person['followups_since_reply'] + 1}"
            self.store.execute("INSERT OR IGNORE INTO timers (key, kind, subject, due_at, payload, created_at) VALUES "
                               "(?, 'followup.due', ?, ?, ?, ?)", key, subject, iso(due),
                               json.dumps({"why": args["why"]}), self.clock.iso())
            return {"timer": key, "due_at": iso(due)}
        if name == "close_commitment":
            key = args["key"].strip().strip("[]")
            if not key.startswith("commit:"):            # models drop the prefix (real run, 2026-12-23)
                key = "commit:" + key
            c = self.store.one("SELECT subject FROM commitments WHERE key=?", key)
            if not c or c["subject"] != subject:
                open_keys = [r["key"] for r in self.store.all("SELECT key FROM commitments WHERE subject=? AND "
                                                               "status='open' ORDER BY id", subject)]
                raise Refusal(f"no commitment {args['key']} for {subject}; its open ones: "
                              f"{', '.join(open_keys) or 'none'}", fixable=bool(open_keys))
            keeping = self.store.one("SELECT key, state FROM outbox WHERE kind='send_message' AND subject=? AND state IN "
                                     "('waiting', 'pending', 'sending') AND json_extract(payload, '$.commitment')=?",
                                     subject, key)
            if keeping:
                # closed while its promise message waited for the owner, the message was refused on its re-check and
                # never went (eval E-compaction-commitment, 2026-12-24): the message closes it when it is sent
                return {"closes_when_sent": keeping["key"], "state": keeping["state"]}
            self.memory.close(key, by=who, note=args["note"])
            return {"closed": key}
        if name == "add_referral":
            pid = "p-" + re.sub(r"[^a-z0-9]+", "-", args["name"].lower()).strip("-")[:24] + "-" + \
                hashlib.sha256(action.to.encode()).hexdigest()[:4]
            if self.people.by_address(action.to):
                raise Refusal(f"{action.to} is already in the pipeline", fixable=False)
            self.people.add(pid, company=person["company"], name=args["name"], address=action.to,
                            role=args.get("role", ""), source={"kind": "referral", "event": source_event},
                            referred_by=subject)
            self.outbox.view(pid, "new", f"referred by {subject}")
            src = ("inbound", source_event)
            self.memory.remember("prospect", pid, "referred_by", subject, source=src, by=who)
            self.memory.remember("prospect", pid, "name", args["name"], source=src, by=who)
            self.memory.remember("prospect", pid, "company", person["company"], source=src, by=who)   # its facts too
            if args.get("role"):
                self.memory.remember("prospect", pid, "role", args["role"], source=src, by=who)
            self._emit(f"new:{pid}", "prospect.new", pid, {"referred_by": subject})
            return {"person": pid}
        if name == "forget_person":
            erased = self.memory.forget(subject, address=person["address"] or "", by=who,
                                        why=f"asked in {source_event or 'their message'}")
            self.people.update(subject, name=None, address=None, role=None, stage="forgotten")
            self.outbox.view(subject, "forgotten", "erased on request")
            self._cancel_timers(subject)
            # what is not about them stays: the approval that released each message (a hash) and its kind; erasing
            # it lost the proof that an edited, approved message was approved (eval E-R11-forget, 2026-12-24)
            self.store.execute("UPDATE outbox SET payload=json_object('forgotten', json('true'), 'approval', "
                               "json_extract(payload, '$.approval'), 'message_kind', json_extract(payload, "
                               "'$.message_kind')) WHERE subject=? AND state IN ('done', 'failed', 'refused')", subject)
            self.store.execute("UPDATE outbox SET state='refused', payload='{\"forgotten\": true}', error='forgotten' "
                               "WHERE subject=? AND state IN ('waiting', 'pending')", subject)
            return {"erased": erased, "_notify": f"A person ({subject}) asked to be forgotten. Done: "
                                                 f"{sum(erased.values())} records erased; their address is kept only as "
                                                 "a hash on the suppression list."}
        raise Refusal(f"no internal tool {name}")

    def _withdraw(self, subject: str, why: str) -> None:
        """What still waits for the owner's approval about this person (an order, a message) is withdrawn: an approval
        that comes later finds nothing waiting, and nothing goes out."""
        self.store.execute("UPDATE outbox SET state='refused', error=? WHERE subject=? AND state='waiting'",
                           f"withdrawn: {why}", subject)
        self.store.execute("UPDATE pilots SET state='refused', updated_at=? WHERE person=? AND state='waiting'",
                           self.clock.iso(), subject)

    def _notify(self, key: str, text: str, subject, record: dict, run_id: str) -> None:
        self.outbox.add(key, "notify_owner", {"subject": f"For your information: {record['id']}", "text": text},
                        agent=f"{record['id']}@{record['version']}", run_id=run_id, subject=subject, tier="act_notify")

    def _effect(self, name: str, action: Action, extra: dict, record: dict, subject, trigger: dict) -> tuple[str, str, dict]:
        """(outbox key from business ids, kind, payload) for an effect."""
        person = extra.get("person")
        stored = {"action": action_dict(action)}
        if name == "send_message":
            mk = action.message_kind
            if mk == "first":
                base = f"send:{subject}:first"
            elif mk == "followup":
                base = f"send:{subject}:followup:{person['first_messages']}:{person['followups_since_reply'] + 1}"
            elif mk == "promise":                   # one message for each promise kept
                base = f"send:{subject}:promise:{action.commitment}"
            elif mk == "update":                    # one piece of news per event (a poll, a wait)
                base = f"send:{subject}:update:{trigger.get('key', 'adhoc')}"
            else:
                last = self.store.one("SELECT event_id FROM messages WHERE subject=? AND direction='in' ORDER BY seq DESC "
                                      "LIMIT 1", subject)
                base = f"send:{subject}:reply:{trigger.get('event_id') or (last or {}).get('event_id', 'none')}"
            return self.outbox.free_key(base), "send_message", {
                **stored, "to": action.to, "subject": action.subject, "body": action.body, "thread": person["thread"],
                "message_kind": mk, "template": action.template, "product": action.product, "claims": action.claims,
                **({"commitment": action.commitment} if action.commitment else {})}
        if name == "book_call":
            product = registry.current(self.store, "product", action.product) if action.product else None
            title = f"Call: {(product or {}).get('name', 'introduction')} with {person['name'] or subject}"
            return self.outbox.free_key(f"book:{subject}:{person['calls_booked'] + 1}"), "book_call", {
                **stored, "at": iso(action.at), "minutes": action.minutes, "attendee": person["address"], "title": title}
        if name == "order_pilot":
            product = extra["product_entry"]
            order_id = f"pilot-{person['company']}-v{product['version']}"
            # a new key only after a refused attempt (the owner's no, or capacity taken first): the order id stays,
            # since a refused order never reached the channel, and one order id is one order there
            return self.outbox.free_key(f"order:{person['company']}:{product['id']}:v{product['version']}"), "order_pilot", {
                **stored, "product": product["id"], "order_id": order_id,
                "order": {"kind": "new_product", "client_name": person["company"],
                          "request_text": action.order["request_text"],
                          "units": action.order["units"], "attendee": person["address"],
                          "title": f"{product['name']} pilot"}}
        if name in ("report_to_owner", "ask_owner"):
            args = json.loads(action.body)
            digest = hashlib.sha256(action.body.encode()).hexdigest()[:12]
            if name == "report_to_owner":
                return f"report:{trigger.get('key', 'adhoc')}:{digest}", "notify_owner", {**stored, **args}
            return f"ask:{digest}", "ask_owner", {**stored, **args}
        raise Refusal(f"no effect {name}")

    # --- the owner's decisions -----------------------------------------------------------------------------------------

    async def decided(self, decision: dict) -> dict:
        """An owner's (or stand-in's) decision on a waiting action. The policy is asked again with the approval: only
        an approval of this exact content releases it, and a rule that now forbids it still wins."""
        row = self.outbox.waiting_for(decision["key"])
        tracer = self.tracer(f"decision-{decision['key'][:12]}")
        if row is None:
            tracer.step(trigger="owner.decision", agent="executor", outcome="ignored",
                        reason=f"no waiting action for {decision['key']}")
            return {"state": "ignored"}
        action = action_from(row["payload"]["action"])
        record = registry.agent(self.store, row["agent"].split("@")[0])
        self.store.execute("INSERT INTO approvals_log (action_key, template, decision, by, at) VALUES (?, ?, ?, ?, ?)",
                           decision["key"], action.template, decision["decision"], decision["by"], self.clock.iso())
        if decision["decision"] == "refused":
            with self.store.tx():
                self.outbox.set(row["key"], state="refused", error=f"refused by {decision['by']}: {decision.get('note', '')}")
                self.store.execute("UPDATE pilots SET state='refused', updated_at=? WHERE order_id=?", self.clock.iso(),
                                   row["payload"].get("order_id", ""))
            tracer.step(trigger="owner.decision", agent=row["agent"], subject=row["subject"], outcome="refused_by_owner",
                        proposed_action=_summary(action), decision="refused", reason=decision.get("note", ""))
            return {"state": "refused", "key": row["key"]}
        payload = dict(row["payload"])
        if decision["decision"] == "edited" and decision.get("note") and decision["by"] == "owner":
            try:                              # the owner's note on an edit is a lesson every later draft sees
                self.memory.remember("business", self.owner_id, f"lesson:{decision['key'][:16]}",
                                     f"{decision['note']} (on {action.template or action.kind})",
                                     source=("owner", decision["key"]), by="owner")
            except MemoryRefused as e:
                tracer.step(trigger="owner.decision", agent="executor", outcome="lesson_refused", reason=str(e))
        if decision["decision"] == "edited" and decision.get("edited"):
            for k in ("subject", "body", "claims", "at", "minutes"):
                if k in decision["edited"]:
                    setattr(action, k, parse(decision["edited"][k]) if k == "at" else decision["edited"][k])
                    payload[k] = decision["edited"][k]
            payload["action"] = action_dict(action)
        approval = {"key": action.key(), "by": decision["by"], "decision": "approved"}
        d = policy.decide(action, record, self.facts(action, approval=approval))
        if not d.may_run():
            still = d.tier == "approve"                     # e.g. the stand-in may not approve this: it keeps waiting
            if not still:
                self.outbox.set(row["key"], state="refused", error="; ".join(d.reasons))
            if d.retry_at and row["kind"] == "order_pilot":
                # two pilots waited for the owner when one place was free; the other one took it. This one is
                # proposed again now, so the customer hears the new date (a stub week left one unplaced, unheard)
                with self.store.tx():
                    self.store.execute("UPDATE pilots SET state='refused', updated_at=?, note=? WHERE order_id=?",
                                       self.clock.iso(), "capacity taken before it was placed",
                                       row["payload"].get("order_id", ""))
                    self._emit(f"pilot-again:{row['key']}:{self.clock.iso()}", "pilot.signed", row["subject"],
                               {"product": action.product, "waited_for_capacity": True})
            tracer.step(trigger="owner.decision", agent=row["agent"], subject=row["subject"],
                        outcome="still_waiting" if still else "refused_on_recheck", proposed_action=_summary(action),
                        tier=d.tier, decision=decision["decision"], reason=d.reason)
            return {"state": "waiting" if still else "refused", "key": row["key"], "reasons": d.reasons}
        payload["approval"] = {"key": decision["key"], "decision": decision["decision"], "by": decision["by"]}
        with self.store.tx():                       # what released it stays on the row (an edit changes the action key)
            self.outbox.set(row["key"], state="pending", payload=payload, action_key=action.key())
            if row["kind"] == "order_pilot":        # it holds its place from now, before it is placed (R8)
                self.store.execute("UPDATE pilots SET state='approved', updated_at=? WHERE order_id=? AND "
                                   "state='waiting'", self.clock.iso(), payload.get("order_id", ""))
        tracer.step(trigger="owner.decision", agent=row["agent"], subject=row["subject"], outcome="released",
                    proposed_action=_summary(action), tier=d.tier, decision=decision["decision"],
                    reason=f"{decision['decision']} by {decision['by']}")
        return {"state": "pending", "key": row["key"]}
