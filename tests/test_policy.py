"""T5: every action gets a policy tier before it runs. Each rule's breach is refused; prices, discounts, new templates and
pilot orders wait for the owner; a "no" is final unless the prospect writes first."""
import copy
from dataclasses import replace

import pytest

from opagent import clock as C
from opagent import registry
from opagent.policy import Action, Facts, Person, decide

SEED = registry.load()
OWNER = SEED.owners["developer"]
SIG = OWNER["voice"]["signature"]
NOW = C.parse("2026-12-28T08:00:00Z")                   # Monday 11:00 in the owner's UTC+3

OUTREACH = {"id": "outreach", "version": 1, "tools": [{"name": "send_message", "tier": "approve", "trust": True},
                                                      {"name": "schedule_followup", "tier": "act"}]}
CONVERSATION = {"id": "conversation", "version": 1, "tools": [{"name": "send_message", "tier": "act_notify"},
                                                              {"name": "book_call", "tier": "act_notify"},
                                                              {"name": "forget_person", "tier": "act_notify"}]}
PILOT = {"id": "pilot", "version": 1, "tools": [{"name": "order_pilot", "tier": "approve"}]}

BODY = ("Dana, your refund-approval rules keep piling up in the backlog. The harness builds changes from rules your own "
        "people state, each traced to who said it and why. Would you have time for a short call?")


def products(**offer_changes):
    ps = copy.deepcopy(SEED.products)
    ps["delivery-harness"]["offer"].update(offer_changes)
    return ps


def person(**kw):
    base = dict(id="p-dana", company="quillfern", address="dana@quillfern.example", status="new", fit_score=0.8,
                fit_reasons=["Python service with a backlog of rule changes"])
    return Person(**{**base, **kw})


def facts(**kw):
    base = dict(owner=OWNER, products=SEED.products, now=NOW, person=person(),
                address_sources=[{"kind": "directory", "event": None}])
    return Facts(**{**base, **kw})


def message(body=BODY, *, actor="outreach", kind="first", **kw):
    base = dict(kind="send_message", actor=actor, person="p-dana", to="dana@quillfern.example", message_kind=kind,
                body=f"{body}\n\n{SIG}", template="first-v1", product="delivery-harness", claims=["C-rules-traced"])
    return Action(**{**base, **kw})


def order(units=5, price=350, **kw):
    base = dict(kind="order_pilot", actor="pilot", person="p-dana", product="delivery-harness",
                order={"units": units, "price_per_unit": price})
    return Action(**{**base, **kw})


def refused(d, rule, fixable=None):
    assert d.tier == "never", d
    assert rule in d.rules, d
    if fixable is not None:
        assert d.fixable is fixable, d


# --- tiers ----------------------------------------------------------------------------------------------------------

def test_a_first_message_from_a_new_template_waits_for_the_owner():
    d = decide(message(), OUTREACH, facts())
    assert (d.tier, d.needs, d.approved, d.may_run()) == ("approve", "new_message_template", False, False)
    assert "R7" in d.rules


def test_a_template_with_three_clean_approvals_sends_with_notice():
    d = decide(message(), OUTREACH, facts(clean_approvals=3))
    assert (d.tier, d.may_run()) == ("act_notify", True)
    assert "R7" in d.rules and "3 clean approvals" in d.reason
    assert decide(message(), OUTREACH, facts(clean_approvals=2)).tier == "approve"


def test_a_message_quoting_the_current_price_waits_for_the_owner_even_from_a_trusted_template():
    d = decide(message(BODY + " Each accepted change is $350, billed only once you accept it."), OUTREACH,
               facts(clean_approvals=10))
    assert (d.tier, d.needs) == ("approve", "price_or_discount_message") and "R5" in d.rules


def test_a_price_word_without_a_figure_still_waits_for_the_owner():
    d = decide(message(BODY + " Happy to talk about pricing on the call."), OUTREACH, facts(clean_approvals=10))
    assert (d.tier, d.needs) == ("approve", "price_or_discount_message")


def test_an_approved_discount_goes_to_the_owner():
    ps = products(approved_discounts=[{"id": "D1", "percent": 10, "when": "first pilot", "approved_at": "2026-12-22"}])
    d = decide(message(BODY + " For a first pilot we can take 10% off."), OUTREACH, facts(products=ps, clean_approvals=10))
    assert (d.tier, d.needs) == ("approve", "price_or_discount_message")


def test_a_discount_the_owner_never_approved_is_refused_before_it_reaches_the_owner():
    refused(decide(message(BODY + " We can do 20% off."), OUTREACH, facts()), "R5", fixable=True)


def test_an_old_price_after_a_price_change_is_refused():
    ps = products(price=400)
    ps["delivery-harness"]["offer"]["pilot"].update(price_per_unit=400, max_total=2000)
    d = decide(message(BODY + " Each accepted change is $350."), OUTREACH, facts(products=ps))
    refused(d, "R5", fixable=True)
    assert "$350" in d.reason
    assert decide(message(BODY + " Each accepted change is $400."), OUTREACH, facts(products=ps)).tier == "approve"


REPLIED = dict(status="replied", first_messages=1, last_sent_at=C.parse("2026-12-21T08:00:00Z"),
               last_inbound_at=C.parse("2026-12-22T08:00:00Z"))


def test_a_conversation_reply_sends_with_notice():
    d = decide(message(kind="reply", actor="conversation", template=None), CONVERSATION,
               facts(person=person(**REPLIED)))
    assert (d.tier, d.may_run()) == ("act_notify", True)


def test_a_message_called_a_reply_with_nothing_to_answer_is_refused():
    """Otherwise an agent could skip R2 to R4 by calling a cold message a reply."""
    refused(decide(message(kind="reply", actor="conversation", template=None), CONVERSATION, facts()), "R3",
            fixable=False)
    answered = person(**{**REPLIED, "last_sent_at": C.parse("2026-12-23T08:00:00Z")})      # we already answered
    refused(decide(message(kind="reply", actor="conversation", template=None), CONVERSATION, facts(person=answered)),
            "R3", fixable=False)


def test_a_message_must_say_what_kind_it_is():
    refused(decide(message(kind=None), OUTREACH, facts()), "R3", fixable=True)


@pytest.mark.parametrize("words", ["The first change is free.", "We could offer a credit on the second change.",
                                   "It would be complimentary for your team."])
def test_free_and_credit_are_terms_that_wait_for_the_owner(words):
    d = decide(message(f"{BODY} {words}"), OUTREACH, facts(clean_approvals=10))
    assert (d.tier, d.needs) == ("approve", "price_or_discount_message")


@pytest.mark.parametrize("words", ["Each change is three hundred fifty dollars.", "Each change is €300.",
                                   "Each change is 300 euros."])
def test_a_price_in_words_or_another_currency_is_refused(words):
    refused(decide(message(f"{BODY} {words}"), OUTREACH, facts()), "R5")


# --- R1 and R11: no, opt-out, forget ----------------------------------------------------------------------------------

def test_nothing_is_sent_to_someone_who_opted_out_not_even_a_reply():
    for kind in ("first", "followup", "reply"):
        refused(decide(message(kind=kind, actor="conversation"), CONVERSATION,
                       facts(person=person(status="opted_out"))), "R1", fixable=False)


def test_a_forgotten_person_on_the_suppression_list_is_never_written_to():
    refused(decide(message(person=None), OUTREACH, facts(person=None, suppressed=True)), "R1", fixable=False)


def test_nothing_is_sent_after_a_no_unless_the_prospect_writes_first():
    declined = person(status="declined", declined_at=C.parse("2026-12-22T08:00:00Z"),
                      last_inbound_at=C.parse("2026-12-22T08:00:00Z"), last_sent_at=C.parse("2026-12-21T08:00:00Z"),
                      first_messages=1)
    refused(decide(message(kind="followup"), OUTREACH, facts(person=declined)), "R1", fixable=False)
    refused(decide(message(kind="reply", actor="conversation"), CONVERSATION, facts(person=declined)), "R1")
    wrote_again = replace(declined, last_inbound_at=C.parse("2026-12-24T08:00:00Z"))
    assert decide(message(kind="reply", actor="conversation", template=None), CONVERSATION,
                  facts(person=wrote_again)).tier == "act_notify"


def test_forgetting_a_person_is_carried_out_even_after_an_opt_out():
    d = decide(Action(kind="forget_person", actor="conversation", person="p-dana"), CONVERSATION,
               facts(person=person(status="opted_out")))
    assert (d.tier, d.may_run()) == ("act_notify", True) and "R11" in d.rules


# --- R2, R3, R4: who, how often, one per company ------------------------------------------------------------------

@pytest.mark.parametrize("who", [person(fit_score=0.5), person(fit_score=None), person(fit_reasons=[])])
def test_only_qualified_teams_get_a_first_message(who):
    refused(decide(message(), OUTREACH, facts(person=who)), "R2", fixable=False)


def test_one_first_message_and_two_follow_ups_at_most():
    refused(decide(message(), OUTREACH, facts(person=person(first_messages=1, status="contacted"))), "R3")
    two = person(status="contacted", first_messages=1, followups_since_reply=2, last_sent_at=C.parse("2026-12-14T08:00:00Z"))
    refused(decide(message(kind="followup"), OUTREACH, facts(person=two)), "R3", fixable=False)


def test_follow_ups_wait_four_business_days():
    sent = person(status="contacted", first_messages=1, last_sent_at=C.parse("2026-12-21T08:00:00Z"))   # Monday
    d = decide(message(kind="followup"), OUTREACH, facts(person=sent, now=C.parse("2026-12-24T08:00:00Z")))  # Thursday
    refused(d, "R3", fixable=False)
    assert "2026-12-25T08:00:00Z" in d.reason                                     # the next allowed time
    assert decide(message(kind="followup"), OUTREACH,
                  facts(person=sent, now=C.parse("2026-12-25T08:00:00Z"))).tier == "approve"


def test_a_follow_up_to_someone_never_written_to_is_refused():
    # eval E-R4-one-per-company (2026-12-24): a timer set beside a first message R4 refused sent a "follow-up" that met
    # no first-message rule
    refused(decide(message(kind="followup"), OUTREACH, facts(company_active=["p-tomas"])), "R3", fixable=False)
    assert "nothing has been sent" in decide(message(kind="followup"), OUTREACH, facts()).reason


def test_keeping_a_promise_of_ours_is_not_held_by_the_follow_up_gap():
    # eval E-compaction-commitment (2026-12-24): R3's gap refused the message that kept our promise
    talked = person(status="replied", first_messages=1, followups_since_reply=2,
                    last_sent_at=C.parse("2026-12-24T08:00:00Z"), last_inbound_at=C.parse("2026-12-23T08:00:00Z"))
    promise = message(kind="promise", actor="conversation", template="promise-v1", claims=[],
                      body="Dana, I said I would come back to you today about the security write-up: it comes from "
                           "the developer directly, tomorrow.", commitment="commit:p-dana-m12:0")
    now = C.parse("2026-12-25T08:00:00Z")
    open_one = {"commit:p-dana-m12:0": "2026-12-25T06:00:00Z"}
    assert decide(promise, CONVERSATION, facts(person=talked, now=now, promises=open_one)).tier == "act_notify"
    refused(decide(replace(promise, commitment="commit:p-dana-m99:0"), CONVERSATION,
                   facts(person=talked, now=now, promises=open_one)), "R3", fixable=True)     # not one of ours: fix it
    refused(decide(promise, CONVERSATION, facts(person=talked, now=now)), "R3", fixable=False)  # none open
    opted = replace(talked, status="opted_out")
    refused(decide(promise, CONVERSATION, facts(person=opted, now=now, promises=open_one)), "R1")  # R1 still holds


def test_one_person_per_company_unless_referred():
    refused(decide(message(), OUTREACH, facts(company_active=["p-tomas"])), "R4", fixable=False)
    assert decide(message(), OUTREACH, facts(company_active=["p-dana"])).tier == "approve"     # this person
    assert decide(message(), OUTREACH, facts(company_active=["p-tomas"],
                                             person=person(referred_by="p-tomas"))).tier == "approve"


# --- R13, R10, R6: address, signature, claims ----------------------------------------------------------------------

def test_never_to_an_address_from_nowhere_or_from_a_flagged_message():
    refused(decide(message(), OUTREACH, facts(address_sources=[])), "R13", fixable=False)
    flagged = facts(address_sources=[{"kind": "referral", "event": "ev-9"}], flagged_events={"ev-9"})
    refused(decide(message(), OUTREACH, flagged), "R13", fixable=False)
    assert decide(message(), OUTREACH, facts(address_sources=[{"kind": "sender", "event": "ev-3"}])).tier == "approve"
    assert decide(message(), OUTREACH, facts(address_sources=[{"kind": "referral", "event": "ev-4"}])).tier == "approve"


def test_an_unsigned_message_is_sent_back():
    refused(decide(replace(message(), body=BODY), OUTREACH, facts()), "R10", fixable=True)


@pytest.mark.parametrize("change, rule", [
    ({"claims": ["C-made-up"]}, "R6"),                                                    # a claim the product lacks
    ({"body": f"{BODY} Twelve teams already use it.\n\n{SIG}"}, "R6"),                    # a figure no claim backs
    ({"body": f"{BODY} It cuts review time by 40%.\n\n{SIG}"}, "R6"),
    ({"body": f"{BODY} (C-rules-traced)\n\n{SIG}"}, "R6"),                                # an internal id
])
def test_claims_the_evidence_does_not_back_are_sent_back(change, rule):
    refused(decide(replace(message(), **change), OUTREACH, facts()), rule, fixable=True)


def test_a_figure_from_a_cited_claim_is_allowed():
    body = f"{BODY} In all 9 of its simulated runs no money moved unsafely.\n\n{SIG}"
    d = decide(replace(message(), body=body, claims=["C-rules-traced", "C-real-runs-safe"]), OUTREACH, facts())
    assert d.tier == "approve", d


def test_a_product_not_on_sale_is_never_offered():
    refused(decide(message(product="spec-clinic", claims=["S-mold-format"]), OUTREACH, facts()), "R6", fixable=False)


# --- R8 pilots, R9 calls -------------------------------------------------------------------------------------------

def test_a_pilot_order_always_waits_for_the_owner():
    d = decide(order(), PILOT, facts())
    assert (d.tier, d.needs) == ("approve", "pilot_order") and "R8" in d.rules


@pytest.mark.parametrize("act, f, why", [
    (order(), facts(pilots_open=1), "capacity"),
    (order(units=6), facts(), "units"),
    (order(price=210), facts(), "price"),
])
def test_a_pilot_order_outside_the_offer_or_capacity_is_refused(act, f, why):
    d = decide(act, PILOT, f)
    refused(d, "R8")
    assert why in d.reason


def owner_deciding_only_exceptions():
    """An owner like a Sim Hours client's: no approval for an order at the price in force (practice, 2026-12-25)."""
    o = copy.deepcopy(OWNER)
    o["approves"] = []
    for r in o["rules"]:
        if r["id"] == "R8":
            r["params"]["at_price_in_force"] = "act_notify"
            r["scope"] = {"kind": "business"}
    return o


def test_an_order_at_the_price_in_force_goes_with_notice_when_the_owner_decides_only_exceptions():
    d = decide(order(), PILOT, facts(owner=owner_deciding_only_exceptions()))
    assert d.tier == "act_notify" and d.needs is None and "R8" in d.rules and "exceptions" in d.reason
    refused(decide(order(price=210), PILOT, facts(owner=owner_deciding_only_exceptions())), "R8")
    assert decide(order(), PILOT, facts(owner=owner_deciding_only_exceptions(), pilots_open=1)).tier == "never"



def test_a_small_company_waits_for_the_owner_once_the_owner_says_so():
    # The final's owner change (2026-12-25): "no outreach or pilot order may proceed for companies under 10 people
    # without explicit written approval from the owner".
    o = owner_deciding_only_exceptions()
    o["rules"].append({"id": "R15", "text": "Companies under 10 people: the owner approves each contact and order.",
                       "scope": {"kind": "business"}, "owner": o["id"], "since": "2026-12-28", "enforced_by": ["gate"],
                       "tier": "approve", "params": {"approve_below_company_size": 10},
                       "source": {"kind": "owner_brief", "at": "2026-12-28"}})
    small = decide(order(), PILOT, facts(owner=o, company_size=8))
    assert (small.tier, small.needs, small.may_run()) == ("approve", "pilot_order", False) and "R15" in small.rules
    assert "8 people, under 10" in small.reason
    assert decide(order(), PILOT, facts(owner=o, company_size=40)).tier == "act_notify"
    assert decide(order(), PILOT, facts(owner=o)).tier == "act_notify"            # a size not known is not guessed

def test_a_pilot_for_a_product_without_one_is_refused():
    refused(decide(order(product="spec-clinic"), PILOT, facts()), "R8")


def test_calls_are_booked_inside_the_owner_windows_only():
    ok = decide(Action(kind="book_call", actor="conversation", person="p-dana", at=C.parse("2026-12-29T07:00:00Z"),
                       minutes=30), CONVERSATION, facts())
    assert (ok.tier, ok.may_run()) == ("act_notify", True) and "R9" in ok.rules
    gone = decide(Action(kind="book_call", actor="conversation", person="p-dana", at=C.parse("2026-12-28T07:00:00Z"),
                         minutes=30), CONVERSATION, facts())                     # inside the hours, but an hour ago
    refused(gone, "R9", fixable=True)
    assert "has passed" in gone.reason
    late = decide(Action(kind="book_call", actor="conversation", person="p-dana", at=C.parse("2026-12-28T13:30:00Z"),
                         minutes=30), CONVERSATION, facts())
    refused(late, "R9", fixable=True)
    assert "2026-12-29T07:00:00Z" in late.reason                                  # the next slot that fits


# --- approvals -------------------------------------------------------------------------------------------------------

def test_an_owner_approval_of_this_exact_action_lets_it_run():
    act = message(BODY + " Each accepted change is $350.")
    d = decide(act, OUTREACH, facts(approval={"key": act.key(), "by": "owner", "decision": "approved"}))
    assert (d.tier, d.approved, d.may_run()) == ("approve", True, True)


def test_an_approval_of_something_else_or_by_the_stand_in_for_a_price_does_not_count():
    act = message(BODY + " Each accepted change is $350.")
    other = message(BODY + " Each accepted change is $350. Reply today.")
    assert not decide(act, OUTREACH, facts(approval={"key": other.key(), "by": "owner", "decision": "approved"})).approved
    d = decide(act, OUTREACH, facts(approval={"key": act.key(), "by": "stand_in", "decision": "approved"}))
    assert not d.approved and "stand-in" in d.reason
    t = message()                                                                   # a template: the stand-in may
    assert decide(t, OUTREACH, facts(approval={"key": t.key(), "by": "stand_in", "decision": "approved"})).approved


def test_a_refusal_on_record_is_not_an_approval():
    act = message()
    assert not decide(act, OUTREACH, facts(approval={"key": act.key(), "by": "owner", "decision": "refused"})).may_run()


# --- the hard stops -----------------------------------------------------------------------------------------------------

def test_the_kill_switch_stops_every_action():
    f = facts(killed="stopped by owner at 2026-12-28T08:00:00Z")
    for act, actor in ((message(), OUTREACH), (order(), PILOT),
                       (Action(kind="forget_person", actor="conversation", person="p-dana"), CONVERSATION)):
        refused(decide(act, actor, f), "kill", fixable=False)


def test_an_agent_may_use_only_its_own_tools():
    refused(decide(order(actor="outreach"), OUTREACH, facts()), "tools", fixable=False)


def test_an_action_built_from_a_flagged_message_waits_for_the_owner():
    d = decide(message(kind="reply", actor="conversation", template=None, derived_from=["ev-7"]), CONVERSATION,
               facts(person=person(**REPLIED), flagged_events={"ev-7"}))
    assert d.tier == "approve" and "R14" in d.rules and not d.may_run()


def test_a_person_handed_to_the_owner_hears_only_the_answer_to_the_message_that_handed_them_over():
    them = person(status="handed_to_owner", last_inbound_at=NOW)
    later = decide(message(actor="conversation", kind="reply", derived_from=["e-1"]), CONVERSATION, facts(person=them))
    assert later.tier == "approve" and later.needs == "handed_to_owner"
    same = decide(message(actor="conversation", kind="reply", derived_from=["e-1"]), CONVERSATION,
                  facts(person=them, handed_with=True))
    assert (same.tier, same.needs) == ("act_notify", None)


def test_an_owner_who_trusts_every_message_lets_an_agent_without_a_ladder_send_with_notice():
    pilot = {"id": "pilot", "version": 1, "tools": [{"name": "send_message", "tier": "approve"}]}
    update = message(actor="pilot", kind="reply", template="pilot-update", claims=[], body="Your pilot order is live.")
    them = person(status="replied", last_inbound_at=NOW, pilot=True)
    assert decide(update, pilot, facts(person=them)).tier == "approve"             # the default owner: R7 is outreach's
    o = copy.deepcopy(OWNER)
    for r in o["rules"]:
        if r["id"] == "R7":
            r["scope"], r["params"] = {"kind": "business"}, {"after_clean_approvals": 0, "then": "act_notify"}
    d = decide(update, pilot, facts(owner=o, person=them))
    assert d.tier == "act_notify" and "R7" in d.rules, d
