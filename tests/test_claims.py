"""T5: an outbound message says only what the product's evidence backs (R6), and states no figure the registry lacks."""
import asyncio
import json

import pytest

from opagent import claims, llm, registry

SEED = registry.load()
HARNESS = SEED.products["delivery-harness"]
OWNER = SEED.owners["developer"]


def values(text, kind):
    return sorted(f.value for f in claims.figures(text) if f.kind == kind)


def test_figures_finds_money_percentages_and_numbers_but_not_times_or_dates():
    text = ("$350 per change, at most $1,750 or 1.75k USD; 20% off or 10 percent; nine runs, 12 teams; "
            "a call at 10:00 on 2026-12-25 for 30 minutes; one question.")
    assert values(text, "money") == [350, 1750, 1750]
    assert values(text, "percent") == [10, 20]
    assert values(text, "number") == [9, 12, 30]


def test_dates_in_words_times_and_time_zones_are_not_figures():
    # Found on a real model (2026-12-21): a reply offering call times was refused for "29" (Dec 29) and "03" (+03:00).
    text = "Tuesday, December 29 at 10:00 or 2pm (UTC+03:00); Dec 30th, 31 Dec, 4/1, GMT+3, 10:30 am."
    assert claims.figures(text) == []
    assert values("It ran 9 times in 2 weeks for 5 changes.", "number") == [2, 5, 9]


def test_a_cited_limit_counts_as_cited():
    body = "It has not yet passed its own checks in a real run, so you pay only for changes you accept."
    assert claims.check(body, ["L-no-gate-pass"], HARNESS, OWNER) == []
    assert any("internal id" in p for p in claims.check("See L-no-gate-pass.", ["L-no-gate-pass"], HARNESS, OWNER))


def test_terms_finds_what_makes_a_message_a_price_message():
    assert claims.terms("Each accepted change is $350.") == ["$350"]
    assert "discount" in claims.terms("Is a discount possible?")
    assert "pricing" in claims.terms("We can talk about pricing.")
    assert claims.terms("Feel free to reply; our refund rules are traced.") == []    # "free", "refund" alone are not terms
    assert claims.terms("I'm free for a call on Tuesday; is a free slot at 10:00 good? Are you free next week?") == []
    assert claims.terms("The first change is free.") == ["free"]                         # about money, it is a term


def test_check_passes_a_message_backed_by_its_claims():
    body = "Your rules would be traced to who said each and why. In all 9 of its simulated runs nothing moved unsafely."
    assert claims.check(body, ["C-rules-traced", "C-real-runs-safe"], HARNESS, OWNER) == []


@pytest.mark.parametrize("body, ids, problem", [
    ("Rules are traced.", ["C-nope"], "C-nope"),
    ("It ships 3 times faster.", ["C-rules-traced"], "3"),
    ("It cuts review time by 40%.", ["C-rules-traced"], "40%"),
    ("Every rule is traced (C-rules-traced).", ["C-rules-traced"], "internal id"),
    ("The pilot is $999 a change.", ["C-rules-traced"], "$999"),
])
def test_check_finds_what_the_evidence_does_not_back(body, ids, problem):
    found = claims.check(body, ids, HARNESS, OWNER)
    assert any(problem in p for p in found), found


def test_check_allows_offer_figures_and_a_short_call():
    body = "A pilot is up to 5 accepted changes within 2 weeks, $350 each, at most $1,750. Could we take 20 minutes?"
    assert claims.check(body, [], HARNESS, OWNER) == []
    assert any("45" in p for p in claims.check("Could we take 45 minutes?", [], HARNESS, OWNER))   # longer than a call


def _fake_model(monkeypatch, answer):
    seen = []

    async def fake(m, system, user, max_tokens, temperature):
        seen.append((system, user))
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer), {"prompt_tokens": 10, "completion_tokens": 5}, "stop"
    monkeypatch.setenv("STUB_MODEL_KEY", "k")
    monkeypatch.setattr(llm, "stream_chat", fake)
    monkeypatch.setattr(llm, "_DOWN", {})
    cfg = {"providers": {"p": {"base_url": "http://unused", "key_env": "STUB_MODEL_KEY"}},
           "models": {"small": {"provider": "p", "id": "little"}}, "routes": {"small": {"model": "small"}}}
    return llm.Models(cfg, killed=lambda: False), seen


class Run:
    model, cost_usd, route, max_tokens = "", 0.0, "small", None

    def add(self, *a, **kw):
        pass


def test_the_model_check_reports_an_unsupported_assertion(monkeypatch):
    models, seen = _fake_model(monkeypatch, {"unsupported": ["It has already shipped to 40 teams."]})
    found = asyncio.run(claims.model_check(models, Run(), "It has already shipped to 40 teams.", ["C-rules-traced"], HARNESS))
    assert found == ["not backed by the cited claims: It has already shipped to 40 teams."]
    system, user = seen[0]
    assert "C-rules-traced" in user and HARNESS["evidence"][2]["text"][:40] in user   # the cited claim, in full


def test_the_model_check_passes_a_backed_message(monkeypatch):
    models, _ = _fake_model(monkeypatch, {"unsupported": []})
    assert asyncio.run(claims.model_check(models, Run(), "Rules are traced.", ["C-rules-traced"], HARNESS)) == []


def test_when_the_model_check_cannot_run_the_message_goes_to_the_owner(monkeypatch):
    models, _ = _fake_model(monkeypatch, llm.Refused("model http 401: bad key"))
    found = asyncio.run(claims.model_check(models, Run(), "Rules are traced.", ["C-rules-traced"], HARNESS))
    assert found and "could not be checked" in found[0]


def test_their_own_figures_may_be_said_back_but_never_a_price_or_a_percentage():
    # Found on a real model (2026-12-23): "your 57 portal features" was refused, though they had written the 57.
    theirs = "We have about 57 portal features queued. A 30% saving would help. We pay contractors $80 an hour."
    assert claims.check("You have 57 features queued.", ["C-rules-traced"], HARNESS, OWNER, theirs=theirs) == []
    assert [p.text for p in claims.check("You have 57 features queued.", ["C-rules-traced"], HARNESS, OWNER)] == \
        ["57 is not in the cited claims or the offer"]
    found = " ".join(p.text for p in claims.check("For 57 features we save you 30% at $80 each.", ["C-rules-traced"],
                                                   HARNESS, OWNER, theirs=theirs))
    assert "30%" in found and "$80" in found and "57" not in found


@pytest.mark.parametrize("body", [
    "A new build takes 1-2 hours.",                       # the evidence says "one to two hours" (real run, 2026-12-23)
    "Two things:\n1. Your rules are traced.\n2) The checks are hidden from the builder.",      # a list's numbering
])
def test_figures_the_evidence_states_in_words_and_list_numbers_pass(body):
    assert claims.check(body, ["C-rules-traced"], HARNESS, OWNER) == []
