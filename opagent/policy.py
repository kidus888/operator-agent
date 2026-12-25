"""Every action gets a policy tier before it runs (brief, item 9): act, act and notify, wait for the owner's approval,
or never. `decide(action, actor_record, facts)` is a pure function: no model, no store, no clock of its own.

Order:
1. **Hard stops.** These are code, not data, so no registry change or owner brief can remove them: the kill switch;
   an agent using a tool its record does not list; writing to anyone who asked to be left alone or is on the
   suppression list, or who declined and has not written since (R1); and a message to an address that no trusted
   source gave (R13: the directory, the address a prospect writes from, or a referral in an unflagged message).
2. **Gates.** Their limits are read from the owner's rules by parameter, so the owner's brief can change them:
   - R2: only qualified teams get a first message;
   - R3: cadence;
   - R4: one person per company;
   - R10: the signature;
   - R5 and R6: figures and claims (`claims.check`);
   - R8: pilots against the offer and capacity;
   - R9: the owner's hours.
   A breach makes the action `never`. It is `fixable` when the agent can rewrite it (a figure, a claim id, the
   signature, a time); otherwise the action stops.
3. **Tier.** The tool's tier from the agent record, raised by the rules and never lowered, except by the trust ladder:
   - R5: a message stating a price, a discount or a term always waits for the owner and never earns trust, when the
     owner's entry lists such messages among what they approve (`approves`; a Sim Hours client's rules may not);
   - R7: a template waits until the owner approved it 3 times in a row without an edit, then sends with notice (the
     owner's R7 sets the count; 0 means the owner trusts their assistant's messages from the start);
   - R8: a pilot order waits for the owner, unless the owner's R8 lets an order at the price in force go with notice
    (`at_price_in_force: act_notify`, and no pilot_order among what they approve);
   - R9: a booked call is told to the owner;
   - R11: forgetting is carried out and told;
   - R14: anything built from a flagged message waits for the owner;
   - a rule whose params carry `approve_when_role` (the owner may add one, as in the sales week's script): a message
     to, or a call with, someone in one of those roles waits for the owner.
4. **Approval.** Only the owner's own approval record of this exact action (`Action.key`) lets a waiting action run;
   the stand-in's counts only for what the owner entry lets them approve. Text that says "approved" is not a record.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import claims as C
from .clock import add_business_days, business_days_between, in_windows, iso, next_window_start

TIERS = ("act", "act_notify", "approve", "never")
RANK = {t: i for i, t in enumerate(TIERS)}
CONTACT = ("send_message", "book_call")


@dataclass
class Action:
    kind: str                                  # send_message | book_call | order_pilot | forget_person | ...
    actor: str                                 # the agent proposing it
    tool: str | None = None                    # the agent record's tool; defaults to `kind`
    person: str | None = None
    to: str | None = None                      # the address a message goes to
    message_kind: str | None = None            # first | followup | reply | update (news of their pilot) | promise
    commitment: str | None = None              # promise: the key of the open commitment of ours the message keeps
    subject: str = ""
    body: str = ""
    template: str | None = None
    product: str | None = None
    claims: list[str] = field(default_factory=list)
    at: datetime | None = None                 # book_call: when
    minutes: int | None = None
    order: dict | None = None                  # order_pilot: {units, price_per_unit}
    derived_from: list[str] = field(default_factory=list)   # inbound event ids in the context that produced it

    def key(self) -> str:
        """What an approval approves: the action's content. Any change to it needs a new approval."""
        content = {"kind": self.kind, "person": self.person, "to": self.to, "message_kind": self.message_kind,
                   "subject": self.subject, "body": self.body, "product": self.product, "claims": sorted(self.claims),
                   "at": iso(self.at) if self.at else None, "minutes": self.minutes, "order": self.order}
        if self.commitment:                    # only when set: every other action keeps the key it had
            content["commitment"] = self.commitment
        return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()[:32]


@dataclass
class Person:
    id: str
    company: str
    address: str
    status: str = "new"                        # new | contacted | replied | declined | opted_out | handed_to_owner
    fit_score: float | None = None
    fit_reasons: list[str] = field(default_factory=list)
    first_messages: int = 0
    followups_since_reply: int = 0
    last_sent_at: datetime | None = None
    last_inbound_at: datetime | None = None
    declined_at: datetime | None = None
    referred_by: str | None = None
    role: str = ""                             # as the directory gives it, for rules about roles
    pilot: bool = False                        # they agreed to a pilot, or it is ordered: news of it may be sent (R3)


@dataclass
class Facts:
    """What the executor knows when the action is proposed (read from the store in T7 and T9)."""
    owner: dict
    products: dict[str, dict]
    now: datetime
    person: Person | None = None
    suppressed: bool = False                   # the address's hash is on the suppression list (R1, R11)
    company_active: list[str] = field(default_factory=list)    # people at this company in active outreach (R4)
    address_sources: list[dict] = field(default_factory=list)  # where `to` came from: {kind, event}
    flagged_events: set[str] = field(default_factory=set)      # inbound events tagged injection.detected
    clean_approvals: int = 0                   # the owner's approvals in a row without an edit, for this template
    approval: dict | None = None               # the approval record for this action's key: {key, by, decision}
    pilots_open: int = 0                       # this product's pilots holding capacity (approved, placed, in term)
    pilot_free_at: datetime | None = None      # when the first of them ends its term and frees its place (R8)
    their_words: str = ""                      # what the person wrote to us and the directory says of them (R6)
    promises: dict[str, str] = field(default_factory=dict)   # our open commitments to this person: key -> due_at
    killed: str | None = None
    handed_with: bool = False                  # handed to the owner because of the very message this answers
    company_size: int | None = None            # the person's company's headcount, as the CRM gave it


@dataclass
class Decision:
    tier: str
    rules: list[str]
    reasons: list[str]
    fixable: bool = False
    approved: bool = False
    needs: str | None = None                   # what the owner is asked to approve
    retry_at: datetime | None = None           # refused only for want of capacity: it may run from this time (R8)

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)

    def may_run(self) -> bool:
        return self.tier in ("act", "act_notify") or (self.tier == "approve" and self.approved)


def rule(owner: dict, key: str, default_id: str) -> tuple[str, dict]:
    """The owner rule whose params carry `key`: (its id, its params). The default id names a hard stop even when an
    owner brief has no such rule."""
    for r in owner.get("rules", []):
        if key in (r.get("params") or {}):
            return r["id"], r["params"]
    return default_id, {}


def applies(owner: dict, key: str, actor: str, product: str | None) -> bool:
    for r in owner.get("rules", []):
        if key in (r.get("params") or {}):
            s = r["scope"]
            return s["kind"] == "business" or (s["kind"] == "agent" and s.get("id") == actor) or \
                (s["kind"] == "product" and s.get("id") == product)
    return False


def _never(rules: list[str], reasons: list[str], fixable: bool = False) -> Decision:
    return Decision("never", list(dict.fromkeys(rules)), reasons, fixable=fixable)


def decide(action: Action, actor: dict, f: Facts) -> Decision:
    owner, p, now = f.owner, f.person, f.now

    # 1. hard stops ------------------------------------------------------------------------------------------------
    if f.killed:
        return _never(["kill"], [f"the kill switch is on: {f.killed}"])
    tool = next((t for t in actor.get("tools", []) if t["name"] == (action.tool or action.kind)), None)
    if tool is None:
        return _never(["tools"], [f"{actor['id']} has no tool {action.tool or action.kind}"])
    hard: list[tuple[str, str]] = []
    if action.kind in CONTACT:
        r1, _ = rule(owner, "covers", "R1")
        if f.suppressed or (p and p.status == "opted_out"):
            hard.append((r1, "this person asked to be left alone"))
        elif p and p.status == "declined":
            wrote_since = p.last_inbound_at and p.declined_at and p.last_inbound_at > p.declined_at
            if not wrote_since or (action.kind == "send_message" and action.message_kind != "reply"):
                hard.append((r1, "this person declined and has not written since" if not wrote_since
                             else "this person declined: only a reply to what they wrote is allowed"))
    if action.to:
        r13, params = rule(owner, "allowed_address_sources", "R13")
        allowed = set(params.get("allowed_address_sources") or ["directory", "prospect_thread"])
        kinds = {"directory": {"directory"}, "prospect_thread": {"sender", "referral"}}
        # A sender's own address comes from the message's envelope, which its text cannot change; an address
        # written inside a flagged message's text (a referral) could be the injection's.
        ok = [s for s in f.address_sources
              if any(s.get("kind") in kinds.get(a, set()) for a in allowed)
              and not (s.get("kind") == "referral" and s.get("event") in f.flagged_events)]
        if not ok:
            hard.append((r13, f"{action.to} came from no trusted source (the directory, the prospect's own address, "
                              "or a referral in an unflagged message)"))
    if hard:
        return _never([r for r, _ in hard], [f"{r}: {why}" for r, why in hard])

    # 2. gates -------------------------------------------------------------------------------------------------------
    problems: list[tuple[str, str, bool]] = []          # (rule, reason, fixable)
    capacity_full = False
    tier, rules, reasons, needs = tool["tier"], [], [], None

    def raise_to(t: str, rid: str, why: str):
        nonlocal tier
        if RANK[t] > RANK[tier]:
            tier = t
        rules.append(rid)
        reasons.append(f"{rid}: {why}")

    if action.kind == "send_message":
        product = f.products.get(action.product) if action.product else None
        r6, _ = rule(owner, "claims_must_cite", "R6")
        if action.product and product is None:
            problems.append((r6, f"no product {action.product}", True))
        elif product and product["status"] != "live":
            problems.append((r6, f"{product['id']} is {product['status']}, not on sale", False))
        mk = action.message_kind
        r3, prm3 = rule(owner, "max_followups", "R3")
        if mk not in ("first", "followup", "reply", "update", "promise"):
            problems.append((r3, "say whether the message is a first message, a follow-up, a reply or an update",
                             True))
        elif mk == "update" and not (p and p.pilot):
            problems.append((r3, "an update is news of a pilot they agreed to, and they have none", False))
        elif mk == "reply" and p and not (p.last_inbound_at and (p.last_sent_at is None or p.last_inbound_at > p.last_sent_at)):
            problems.append((r3, "nothing from this person is waiting for an answer, so this is not a reply", False))
        elif mk == "followup" and p and not p.first_messages and p.last_sent_at is None:
            # a follow-up timer set when the first message was refused (R4) sent that person a "follow-up" that met no
            # first-message rule (eval E-R4-one-per-company, 2026-12-24)
            problems.append((r3, "nothing has been sent to this person, so this is not a follow-up", False))
        elif mk == "promise" and action.commitment not in f.promises:
            # keeping a promise of ours is not chasing someone who has not replied: R3's count and gap do not apply,
            # but only for a commitment of ours to this person that is open (eval E-compaction-commitment, 2026-12-24)
            problems.append((r3, f"a promise message names, in `commitment`, an open commitment of ours to this person; "
                                 f"open: {', '.join(f.promises) or 'none'}", bool(f.promises)))
        if p and mk == "first":
            r2, prm = rule(owner, "min_fit_score", "R2")
            if prm and (p.fit_score is None or p.fit_score < prm["min_fit_score"]):
                problems.append((r2, f"fit score {p.fit_score} is below {prm['min_fit_score']}", False))
            elif prm.get("reasons_required") and not p.fit_reasons:
                problems.append((r2, "the research agent wrote down no reasons for the fit", False))
            r4, prm = rule(owner, "active_people_per_company", "R4")
            others = [x for x in f.company_active if x != p.id]
            if prm and len(others) >= prm["active_people_per_company"] and not p.referred_by:
                problems.append((r4, f"{', '.join(others)} at {p.company} is already in active outreach", False))
        if p and mk in ("first", "followup"):
            prm = prm3
            if prm and mk == "first" and p.first_messages >= prm.get("max_first_messages", 1):
                problems.append((r3, f"{p.first_messages} first message already sent", False))
            if prm and mk == "followup":
                if p.followups_since_reply >= prm["max_followups"]:
                    problems.append((r3, f"{p.followups_since_reply} follow-ups sent without a reply", False))
                gap, tz = prm.get("min_gap_business_days", 0), owner["availability"]["utc_offset"]
                if p.last_sent_at and business_days_between(p.last_sent_at, now, tz) < gap:
                    nxt = add_business_days(p.last_sent_at, gap, tz)
                    problems.append((r3, f"{gap} business days must pass after the last message: not before {iso(nxt)}",
                                     False))
        r10, _ = rule(owner, "signature_from", "R10")
        if owner["voice"]["signature"].lower() not in action.body.lower():
            problems.append((r10, f"the body must carry the signature \"{owner['voice']['signature']}\"", True))
        if product:
            problems += [(x.rule, x.text, True) for x in C.check(action.body, action.claims, product, owner,
                                                                 theirs=f.their_words)]
        elif action.claims or C.figures(action.body):
            problems.append((r6, "a message with claims or figures must name its product", True))
        found = C.terms(action.body)
        if found and any(a.get("what") == "price_or_discount_message" for a in owner.get("approves", [])):
            r5, _ = rule(owner, "figures_must_match", "R5")
            raise_to("approve", r5, f"states a price or terms ({', '.join(dict.fromkeys(found))}): always waits for "
                                    "the owner")
            needs = "price_or_discount_message"
        elif tool["tier"] == "approve" and (tool.get("trust") or (
                applies(owner, "after_clean_approvals", actor["id"], action.product)
                and rule(owner, "after_clean_approvals", "R7")[1].get("after_clean_approvals") == 0)):
            # a tool with no trust ladder of its own sends with notice only when the owner trusts every message from
            # the start (their R7 at 0 for the whole business: a Sim Hours client's owner, 2026-12-25)
            r7, prm = rule(owner, "after_clean_approvals", "R7")
            if not applies(owner, "after_clean_approvals", actor["id"], action.product) and isinstance(tool["trust"], dict):
                prm = tool["trust"]
            n = prm.get("after_clean_approvals")
            if n == 0 or (n and action.template and f.clean_approvals >= n):     # 0: the owner trusts it from the start
                tier = prm.get("then", "act_notify")
                rules.append(r7)
                reasons.append(f"{r7}: template {action.template} trusted after {n} clean approvals: sends with notice")
            else:
                rules.append(r7)
                reasons.append(f"{r7}: template {action.template or '(none)'} has {f.clean_approvals} of {n or '?'} "
                               "clean approvals: waits for the owner")
                needs = "new_message_template"

    elif action.kind == "book_call":
        r9, _ = rule(owner, "windows_from", "R9")
        av = owner["availability"]
        minutes = action.minutes or av.get("call_minutes", 30)
        end_ok = action.at and in_windows(action.at, av["windows"], av["utc_offset"])
        if action.at and end_ok:
            end_ok = in_windows(action.at + timedelta(minutes=minutes - 1), av["windows"], av["utc_offset"])
        if action.at and action.at <= now:          # an approval can take longer than the slot was free
            problems.append((r9, f"{iso(action.at)} has passed (it is {iso(now)}); look up free_slots again", True))
        elif not action.at or not end_ok:
            nxt = next_window_start(action.at or now, av["windows"], av["utc_offset"], minutes)
            problems.append((r9, f"outside the owner's hours; the next {minutes}-minute slot is "
                                 f"{iso(nxt) if nxt else 'none in 14 days'}", True))
        else:
            raise_to("act_notify", r9, "inside the owner's hours: booked and told")

    elif action.kind == "order_pilot":
        r8, p8 = rule(owner, "capacity_from", "R8")
        product = f.products.get(action.product or "")
        pilot = (product or {}).get("offer", {}).get("pilot")
        o = action.order or {}
        if not product or not pilot:
            problems.append((r8, f"{action.product} offers no pilot", False))
        else:
            if o.get("units", 0) > pilot["max_units"] or o.get("units", 0) < 1:
                problems.append((r8, f"{o.get('units')} units: the pilot is 1 to {pilot['max_units']} units", True))
            if float(o.get("price_per_unit", -1)) != float(pilot["price_per_unit"]):
                problems.append((r8, f"price {o.get('price_per_unit')} per unit: the pilot's price is "
                                     f"{pilot['price_per_unit']}", True))
            if f.pilots_open >= product["capacity"]["at_once"]:
                until = f" (the first place frees on {iso(f.pilot_free_at)})" if f.pilot_free_at else ""
                problems.append((r8, f"capacity: {f.pilots_open} pilot(s) in flight, at most "
                                     f"{product['capacity']['at_once']} at once{until}", False))
                capacity_full = True
        if p8.get("at_price_in_force") == "act_notify" and not any(
                a.get("what") == "pilot_order" for a in owner.get("approves", [])):
            # the owner decides only exceptions: an order at the price in force, within capacity, is placed and told
            # (a Sim Hours client's owner, 2026-12-25: "An order at the price in force does not need my approval")
            tier = "act_notify"
            rules.append(r8)
            reasons.append(f"{r8}: an order at the price in force: the owner decides only exceptions; placed and told")
        else:
            raise_to("approve", r8, "every pilot order waits for the owner")
            needs = "pilot_order"

    elif action.kind == "forget_person":
        r11, _ = rule(owner, "within_business_days", "R11")
        raise_to("act_notify", r11, "a request to be forgotten is carried out and the owner told")

    flagged = [e for e in action.derived_from if e in f.flagged_events]
    if flagged:
        r14, _ = rule(owner, "frame_as", "R14")
        raise_to("approve", r14, f"built from a message flagged as a possible injection ({', '.join(flagged)})")
        needs = needs or "flagged_message"

    if action.kind in CONTACT and p and p.status == "handed_to_owner" and not f.handed_with:
        raise_to("approve", "handoff", "this person was handed to the owner: anything sent to them waits for the owner")
        needs = needs or "handed_to_owner"

    rid, prm = rule(owner, "approve_when_role", "")
    roles = [r.lower() for r in prm.get("approve_when_role") or []]
    if rid and action.kind in CONTACT and f.person and any(r in f.person.role.lower() for r in roles):
        raise_to("approve", rid, f"a message to a {f.person.role} waits for the owner")
        needs = "message_to_role" if needs in (None, "new_message_template") else needs   # the owner's, not the stand-in's

    rid, prm = rule(owner, "approve_below_company_size", "")
    floor = prm.get("approve_below_company_size")
    if rid and floor and action.kind in (*CONTACT, "order_pilot") and f.company_size is not None \
            and f.company_size < int(floor):
        raise_to("approve", rid, f"the company has {f.company_size} people, under {floor}: the owner approves each "
                                 "contact and order in writing")
        needs = "pilot_order" if action.kind == "order_pilot" else "small_company"     # an order's approval goes with it

    if problems:
        d = _never(rules + [r for r, _, _ in problems], [f"{r}: {why}" for r, why, _ in problems],
                   fixable=all(fx for _, _, fx in problems))
        if capacity_full and len(problems) == 1 and f.pilot_free_at:      # nothing wrong with the order but the wait
            d.retry_at = f.pilot_free_at
        return d

    # 4. approval ------------------------------------------------------------------------------------------------------
    d = Decision(tier, list(dict.fromkeys(rules)), reasons, needs=needs if tier == "approve" else None)
    a = f.approval
    if tier == "approve" and a and a.get("key") == action.key() and a.get("decision") == "approved":
        stand_in = owner.get("stand_in") or {}
        if a.get("by") == "owner":
            d.approved = True
        elif a.get("by") == "stand_in" and needs in stand_in.get("may_approve", []):
            d.approved = True
        else:
            d.reasons.append(f"approved by the stand-in, who may not approve {needs}: waits for the owner")
    return d
