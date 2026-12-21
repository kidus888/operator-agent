"""T2: the business as data. The seed registry validates, the documents are rendered from it, and every claim and
limit points at a file that exists at a pushed commit."""
import copy
import os
import shutil
import sys
from pathlib import Path

import pytest
import yaml

from opagent import registry

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import check_evidence  # noqa: E402
import render  # noqa: E402


@pytest.fixture
def seed():
    return registry.load()


def test_the_seed_registry_is_valid(seed):
    assert registry.problems(seed) == []
    assert set(seed.owners) == {"developer"}
    assert set(seed.products) == {"delivery-harness", "spec-clinic"}


def test_rules_meet_the_brief(seed):
    """At least ten numbered rules, each naming its owner and scope, with all three scope kinds used, covering who may be
    contacted, how often, what needs approval, prices and discounts, and opt-outs."""
    rules = seed.owners["developer"]["rules"]
    assert len(rules) >= 10
    assert [r["id"] for r in rules] == [f"R{i}" for i in range(1, len(rules) + 1)]
    assert {r["scope"]["kind"] for r in rules} == {"business", "product", "agent"}
    text = " ".join(r["text"].lower() for r in rules)
    for topic in ("left alone", "follow-up", "approval", "price", "discount", "forgotten"):
        assert topic in text, topic
    r5 = next(r for r in rules if r["id"] == "R5")       # brief item 9: prices and discounts always wait for the owner
    assert r5["tier"] == "approve" and r5["params"]["trust_ladder"] is False


def test_the_harness_offer_is_honest_about_its_record(seed):
    p = seed.products["delivery-harness"]
    assert p["status"] == "live" and p["offer"]["approved_discounts"] == []
    pilot = p["offer"]["pilot"]
    assert pilot["billing"] == "per_accepted_unit" and pilot["max_total"] == pilot["price_per_unit"] * pilot["max_units"]
    limits = {lim["limit_id"] for lim in p["limits"]}
    assert {"L-no-gate-pass", "L-simulated-only", "L-python-only"} <= limits
    shipped = next(o for o in p["objections"] if o["id"] == "O-shipped-before")
    assert shipped["a"].startswith("Not yet") and "L-no-gate-pass" in shipped["limits"]


def test_the_second_product_uses_another_channel_and_waits_for_it(seed):
    p = seed.products["spec-clinic"]
    assert p["delivery_channel"]["kind"] == "owner_calendar" != seed.products["delivery-harness"]["delivery_channel"]["kind"]
    assert p["status"] == "draft"                         # goes live by a data change once the channel exists (T8)
    assert [x["id"] for x in seed.live_products()] == ["delivery-harness"]


def _broken(tmp_path, change):
    """A copy of the registry with one entry changed by `change(products, owners)`."""
    root = tmp_path / "registry"
    shutil.copytree(registry.ROOT, root)
    seed = registry.load(root)
    change(seed.products, seed.owners)
    for (folder, key), path in seed.files.items():
        new = root / folder / path.name
        new.write_text(yaml.safe_dump(getattr(seed, folder)[key], sort_keys=False))
    return registry.problems(registry.load(root), root)


@pytest.mark.parametrize("change, expect", [
    (lambda p, o: p["delivery-harness"].update(status="selling"), "status"),
    (lambda p, o: p["delivery-harness"]["evidence"][0].update(sources=[]), "evidence/0/sources"),
    (lambda p, o: p["delivery-harness"]["evidence"][0]["sources"][0].pop("commit"), "'commit' is a required property"),
    (lambda p, o: p["delivery-harness"]["delivery_channel"].update(kind="carrier_pigeon"), "delivery_channel/kind"),
    (lambda p, o: p["delivery-harness"]["objections"][0].update(evidence=["C-made-up"]), "cites claim C-made-up"),
    (lambda p, o: p["delivery-harness"]["offer"]["pilot"].update(max_total=1200), "is not price_per_unit x max_units"),
    (lambda p, o: p["spec-clinic"].update(owner="someone-else"), "has no owner entry"),
    (lambda p, o: o["developer"]["rules"].append(copy.deepcopy(o["developer"]["rules"][0])), "R1 appears twice"),
    (lambda p, o: o["developer"].update(rules=o["developer"]["rules"][:9]), "rules"),
    (lambda p, o: o["developer"]["rules"][6].update(scope={"kind": "agent"}), "rules/6/scope"),
])
def test_a_broken_entry_is_refused(tmp_path, change, expect):
    found = _broken(tmp_path, change)
    assert any(expect in f for f in found), found


def test_offer_and_rules_documents_are_rendered_from_the_registry(seed):
    assert (ROOT / "OFFER.md").read_text() == render.render_offer(seed), "OFFER.md is stale: run scripts/render.py"
    assert (ROOT / "RULES.md").read_text() == render.render_rules(seed), "RULES.md is stale: run scripts/render.py"
    assert (ROOT / "AGENTS.md").read_text() == render.render_agents(seed), "AGENTS.md is stale: run scripts/render.py"


def test_the_offer_shows_every_claim_and_limit_with_a_link(seed):
    offer = render.render_offer(seed)
    for pid, item, s in registry.sources(seed):
        assert f"`{item}`" in offer and registry.source_url(s) in offer


@pytest.mark.skipif(not (Path(os.environ.get("WEEK2_REPO", Path.home() / "Projects" / "trp2-delivery-harness")) / ".git").exists(),
                    reason="no local clone of the Week 2 repository to check sources against")
def test_every_evidence_source_exists_at_a_pushed_commit(seed):
    assert check_evidence.check(seed) == []
