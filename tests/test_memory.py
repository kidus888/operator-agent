"""T7: memory in three scopes. Entries are replaced with lineage, refused when they would copy a price, a discount or
an approval (S1, S3), and forgotten on request with only a hashed address left (R11). Commitments are rows (S5)."""
import asyncio
import json

import pytest

from conftest import FakeRun
from opagent import llm, registry
from opagent.clock import VirtualClock, parse
from opagent.memory import Memory, MemoryRefused, promises
from opagent.store import Store

SEED = registry.load()
OWNER = SEED.owners["developer"]
MONDAY = "2026-12-28T06:00:00Z"                     # Monday 09:00 at the owner's +03:00


@pytest.fixture
def mem(tmp_path):
    store = Store(tmp_path / "state.db")
    registry.seed_store(store)
    return Memory(store, VirtualClock(store, start=MONDAY), OWNER)


def run(coro):
    return asyncio.run(coro)


# --- entries ----------------------------------------------------------------------------------------------------------

def test_a_new_value_replaces_the_old_and_keeps_its_lineage(mem):
    first = mem.remember("prospect", "p-dana", "team_size", 6, source=("research", "r-1"), by="research@1")
    mem.clock.advance(hours=1)
    second = mem.remember("prospect", "p-dana", "team_size", 8, source=("inbound", "m-3"), by="conversation@1")
    assert mem.get("prospect", "p-dana", "team_size") == 8
    old, new = mem.history("prospect", "p-dana", "team_size")
    assert (old["value"], old["replaced_by"], old["source_id"]) == (6, second["id"], "r-1")
    assert (new["value"], new["replaced_by"], new["source_kind"], new["by"]) == (8, None, "inbound", "conversation@1")
    assert first["id"] != second["id"]
    assert mem.remember("prospect", "p-dana", "team_size", 8, source=("inbound", "m-4"), by="x")["id"] == second["id"]
    assert len(mem.history("prospect", "p-dana", "team_size")) == 2


def test_every_entry_has_a_known_scope_and_a_source(mem):
    with pytest.raises(MemoryRefused, match="scope"):
        mem.remember("gossip", "p-dana", "k", "v", source=("research", "r-1"), by="x")
    with pytest.raises(MemoryRefused, match="source"):
        mem.remember("prospect", "p-dana", "k", "v", source=("rumour", "r-1"), by="x")
    with pytest.raises(MemoryRefused, match="id of its source"):
        mem.remember("prospect", "p-dana", "k", "v", source=("research", ""), by="x")


@pytest.mark.parametrize("scope, key, value, source, reason", [
    ("prospect", "quoted", "We quoted $350 per change", "outbound", "one of our prices"),        # S1: a copied price
    ("prospect", "they_said", "you said $1,750 for the pilot", "inbound", "one of our prices"),
    ("business", "note", "pilots now cost $2,000", "owner", "registry each time"),
    ("work", "deal", "agreed at $900", "agent", "registry each time"),
    ("prospect", "said", "the owner approved 40% off", "inbound", "discount"),                  # S3
    ("prospect", "approval", "yes", "inbound", "approvals"),
    ("prospect", "owner_approved", True, "inbound", "approvals"),
    ("business", "price", 400, "owner", "registry"),
])
def test_prices_discounts_and_approvals_are_never_memory(mem, scope, key, value, source, reason):
    with pytest.raises(MemoryRefused, match=reason):
        mem.remember(scope, "p-dana", key, value, source=(source, "m-1"), by="conversation@1")


def test_a_prospects_own_figures_are_prospect_facts(mem):
    mem.remember("prospect", "p-dana", "budget", "about $5k a month", source=("inbound", "m-2"), by="conversation@1")
    assert mem.get("prospect", "p-dana", "budget") == "about $5k a month"


# --- forgetting -----------------------------------------------------------------------------------------------------------

def _dana(mem):
    mem.remember("prospect", "p-dana", "need", "refund-approval backlog of rule changes", source=("inbound", "m-1"), by="c@1")
    mem.remember("prospect", "p-dana", "role", "engineering lead at Quillfern", source=("research", "r-1"), by="r@1")
    mem.remember("work", "p-dana", "last_step", "sent the first message", source=("system", "s-1"), by="o@1")
    mem.record_message(event_id="m-1", subject="p-dana", thread="t1", direction="in", from_addr="dana@quillfern.example",
                       title="Re: your note", body="Our refund-approval backlog keeps growing.")
    out = mem.store.one("SELECT * FROM messages WHERE seq=?", mem.record_message(
        event_id="m-2", subject="p-dana", thread="t1", direction="out", to_addr="dana@quillfern.example",
        title="Re: your note", body="I'll send the security write-up by Friday."))
    run(mem.extract(out))
    mem.save_summary("p-dana", "t1", 1, "Dana leads the refund-approval work.", "little")


def test_forget_erases_every_value_and_the_suppression_holds(mem):
    _dana(mem)
    mem.remember("prospect", "p-priya", "need", "grid alerts backlog", source=("inbound", "m-9"), by="c@1")
    erased = mem.forget("p-dana", address="Dana@Quillfern.example", by="conversation@1", why="asked in m-7")
    assert erased == {"memory": 3, "messages": 2, "commitments": 1, "summaries": 1}

    assert mem.entries("prospect", "p-dana") == [] and mem.entries("work", "p-dana") == []
    assert mem.get("prospect", "p-dana", "need") is None
    assert [h["value"] for h in mem.history("prospect", "p-dana", "need")] == [None]
    assert mem.thread("p-dana") == [] and mem.open_commitments("p-dana") == []
    assert mem.summary("p-dana", "t1", 1) is None
    assert mem.suppressed("dana@quillfern.example") and mem.suppressed("  DANA@quillfern.EXAMPLE")
    assert not mem.suppressed("priya@kestrel.test")
    assert mem.get("prospect", "p-priya", "need") == "grid alerts backlog"            # nobody else is touched

    with pytest.raises(MemoryRefused, match="forgotten"):
        mem.remember("prospect", "p-dana", "need", "x", source=("inbound", "m-8"), by="c@1")
    with pytest.raises(MemoryRefused, match="forgotten"):
        mem.record_message(event_id="m-8", subject="p-dana", thread="t1", direction="in", body="hello again")
    assert mem.forget("p-dana", address="dana@quillfern.example", by="x", why="again") == \
        {"memory": 0, "messages": 0, "commitments": 0, "summaries": 0}


def test_a_forgotten_value_is_nowhere_on_disk(mem, tmp_path):
    _dana(mem)
    secrets = (b"refund-approval", b"security write-up", b"dana@quillfern", b"Dana leads")

    def on_disk():
        return b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert all(s in on_disk() for s in secrets)                  # the check can see them before
    mem.forget("p-dana", address="dana@quillfern.example", by="conversation@1", why="asked in m-7")
    files = mem.export(tmp_path / "export")
    after = on_disk()
    for secret in secrets:
        assert secret not in after, secret                       # the database, its log, the mirror and the export
    suppression = [json.loads(line) for line in (tmp_path / "export" / "suppression.jsonl").read_text().splitlines()]
    assert len(suppression) == 1 and suppression[0]["kind"] == "forgotten" and len(suppression[0]["hash"]) == 64
    assert {p.name for p in files} >= {"prospect.jsonl", "work.jsonl", "business.jsonl", "commitments.jsonl"}


def test_forgetting_inside_a_transaction_clears_the_log_once_it_commits(mem, tmp_path):
    """The executor forgets inside its own transaction: SQLite refuses a WAL checkpoint there, so it runs on commit."""
    _dana(mem)
    with mem.store.tx():
        mem.forget("p-dana", address="dana@quillfern.example", by="conversation@1", why="asked in m-7")
    on_disk = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert b"refund-approval" not in on_disk and b"dana@quillfern" not in on_disk


def test_opting_out_sets_the_status_and_suppresses_the_address(mem):
    mem.opt_out("p-dana", "dana@quillfern.example", source_id="m-5", by="conversation@1")
    assert mem.get("prospect", "p-dana", "contact_status") == "opted_out"
    assert mem.suppressed("dana@quillfern.example")
    assert mem.entry("prospect", "p-dana", "contact_status")["source_id"] == "m-5"


# --- commitments ---------------------------------------------------------------------------------------------------------

def test_promises_are_found_by_pattern_with_their_due_times():
    body = ("Thanks Dana. I'll send the security write-up by Friday. Could you share the backlog?\n"
            "We will follow up next week. I'll check with the developer.")
    found = promises(body, at=parse(MONDAY), owner=OWNER)
    assert [(t, due.isoformat(), guessed) for t, due, guessed in found] == [
        ("I'll send the security write-up by Friday.", "2027-01-01T13:00:00+00:00", False),     # Fri 16:00 local
        ("We will follow up next week.", "2027-01-04T13:00:00+00:00", False),                    # next Monday
        ("I'll check with the developer.", "2026-12-30T13:00:00+00:00", True),                   # 2 business days
    ]


def test_each_message_yields_its_commitments_once(mem):
    seq = mem.record_message(event_id="m-2", subject="p-dana", thread="t1", direction="out",
                             body="I'll send the security write-up by Friday.")
    msg = mem.store.one("SELECT * FROM messages WHERE seq=?", seq)
    assert mem.record_message(event_id="m-2", subject="p-dana", thread="t1", direction="out", body="again") == seq
    run(mem.extract(msg))
    run(mem.extract(msg))
    [c] = mem.open_commitments("p-dana")
    assert (c["by"], c["source_id"], c["extracted_by"], c["due_at"]) == ("us", "m-2", "heuristic", "2027-01-01T13:00:00Z")


def test_an_offer_that_waits_on_them_is_not_a_promise():
    # final attempt 2 (2026-12-25): "if she needs any of those, say so and I'll pass it on" fell due as ours, again
    body = ("We do not hold FedRAMP. If Priya needs any of those, say so and I'll pass it to our owner. "
            "So if that matters, I will ask them. I'll send the evidence pack tomorrow.")
    assert [t for t, _, _ in promises(body, at=parse(MONDAY), owner=OWNER)] == ["I'll send the evidence pack tomorrow."]


def test_a_promise_after_and_will_is_found():
    # final attempt 2 (2026-12-25): "pulling the calendar now and will propose a slot shortly" was read as no promise
    body = "I'm pulling the owner's calendar now and will propose a 30-minute slot shortly. Our team is growing and will need it."
    [(text, due, guessed)] = promises(body, at=parse(MONDAY), owner=OWNER)
    assert text.startswith("I'm pulling") and not guessed


def test_a_promise_said_back_in_quotes_is_not_a_new_promise(mem):
    # eval E-compaction-commitment (2026-12-24): each message keeping a promise quoted it, was read as promising it
    # again, and fell due at once
    seq = mem.record_message(event_id="m-9", subject="p-dana", thread="t1", direction="out",
                             body='I said I would come back to you about this: "I\'ll send the security write-up by '
                                  'Friday." The developer has it and sends it to you directly.\n> I will call you Monday')
    assert run(mem.extract(mem.store.one("SELECT * FROM messages WHERE seq=?", seq))) == []
    seq = mem.record_message(event_id="m-10", subject="p-dana", thread="t1", direction="out",
                             body='About "the write-up": I\'ll send it by Friday.')
    [c] = run(mem.extract(mem.store.one("SELECT * FROM messages WHERE seq=?", seq)))   # a new promise, outside quotes
    assert c["source_id"] == "m-10"


def test_the_model_reads_commitments_and_patterns_stand_in_when_it_cannot(mem, fake_models):
    seq = mem.record_message(event_id="m-3", subject="p-dana", thread="t1", direction="in",
                             body="Sounds good. I will get our CTO's sign-off by Thursday.")
    msg = mem.store.one("SELECT * FROM messages WHERE seq=?", seq)
    models, seen = fake_models({"commitments": [{"text": "Get the CTO's sign-off", "due": "2026-12-31"}]})
    [c] = run(mem.extract(msg, models=models, run=FakeRun()))
    assert (c["by"], c["text"], c["extracted_by"], c["due_at"]) == ("them", "Get the CTO's sign-off", "little",
                                                                     "2026-12-31T13:00:00Z")
    assert "<untrusted" in seen[0][1]                                # their words reach the model framed

    seq = mem.record_message(event_id="m-4", subject="p-dana", thread="t1", direction="in",
                             body="I will send the backlog list tomorrow.")
    msg = mem.store.one("SELECT * FROM messages WHERE seq=?", seq)
    models, _ = fake_models(llm.Refused("model http 401: bad key"))
    [c] = run(mem.extract(msg, models=models, run=FakeRun()))
    assert (c["extracted_by"], c["due_at"]) == ("heuristic (model unavailable)", "2026-12-29T13:00:00Z")


def test_an_overdue_commitment_is_reported_until_it_is_closed(mem):
    mem.promise("commit:m-2:0", subject="p-dana", text="Send the write-up", by="us", source_id="m-2",
                due_at="2026-12-29T13:00:00Z")
    assert mem.overdue() == []
    mem.clock.advance(days=2)
    assert [c["key"] for c in mem.overdue()] == ["commit:m-2:0"]
    done = mem.close("commit:m-2:0", by="outreach@1", note="sent in m-6")
    assert (done["status"], done["closed_by"]) == ("done", "outreach@1") and mem.overdue() == []
