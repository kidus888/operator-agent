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


def test_terms_finds_what_makes_a_message_a_price_message():
    assert claims.terms("Each accepted change is $350.") == ["$350"]
    assert "discount" in claims.terms("Is a discount possible?")
    assert "pricing" in claims.terms("We can talk about pricing.")
    assert claims.terms("Feel free to reply; our refund rules are traced.") == []    # "free", "refund" alone are not terms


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
