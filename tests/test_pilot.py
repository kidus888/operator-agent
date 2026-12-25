"""T12: the pilot hand-off. A pilot holds the product's place from the owner's approval to the end of its term (R8), a
yes that finds the place taken waits for it and is told when it can start, and the order's status reaches the customer
as messages, through policy, only when it moved. The stand-in front door stands in for the channel here; the same path
against Week 2's own front door is tests/test_pilot_week2.py."""
import json
from datetime import timedelta

import scripted_agents
from opagent.clock import parse
from opagent.people import pilot_places
from opagent.services.factory import FactoryChannel, standin_app
from sim.measure import _over_capacity
from wiring import SEED, System

SECRET = "whsec_" + "c2VjcmV0LWZvci10ZXN0cy1vbmx5LTEyMzQ1Ng=="          # a test-only key
HARNESS = SEED.products["delivery-harness"]
PEOPLE = {"p-dana": ("quillfern", "dana@quillfern.example"), "p-ezra": ("orchardline", "ezra@orchardline.example")}


def _open(tmp, fake_models, serve, *, lead_hours=2.0):
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp, models, heartbeat=True)
    s.world.add_company("orchardline", "Orchardline", sector="services", stack="Python (FastAPI)",
                        notes="a backlog of rule changes waiting")
    s.world.add_person("p-ezra", "orchardline", "Ezra Moss", PEOPLE["p-ezra"][1], role="engineering lead")
    url = serve(standin_app(s.world, SECRET, lead_hours=lead_hours)) + "/mcp"
    s.ports.delivery["factory_contract_v1"] = FactoryChannel(url, SECRET, run_id="test")
    return s


def _settle(s, rounds=30, approve=True):
    """Run until nothing is left, the owner approving whatever waits. One event loop for the whole of it, and the
    channel closed at its end: an MCP session does not outlive the loop it was opened in."""
    async def go():
        try:
            for _ in range(rounds):
                await s.dispatch.step(s.ports)
                pending = s.world.db.all("SELECT key FROM approvals WHERE status='pending' ORDER BY at, key") \
                    if approve else []
                for a in pending:
                    s.world.decide(a["key"], "approved")
                if not pending and s.dispatch.quiet():
                    return
        finally:
            await s.ports.delivery["factory_contract_v1"].close()
    s.go(go())


def _contacted(s, *people):
    for p in people:
        s.go(s.dispatch.add_prospect(s.ports, p))
    _settle(s)


def _agree(s, person):
    address = PEOPLE[person][1]
    [first] = [m for m in s.world.sent(address)][:1]
    s.world.receive(address, "Re: Your rule-change backlog", "Thanks. We agree to the pilot for three changes.",
                    thread=first["thread"])


def _mail(s, person, words):
    return [m for m in s.world.sent(PEOPLE[person][1]) if words in m["body"]]


def test_a_pilot_holds_its_place_from_approval_to_the_end_of_its_term(tmp_path, fake_models, serve):
    s = _open(tmp_path, fake_models, serve)
    now = s.clock.now()
    add = "INSERT INTO pilots (order_id, product, company, person, channel, state, units, updated_at, placed_at) " \
          "VALUES (?, 'delivery-harness', 'c', 'p', 'factory_contract_v1', ?, 1, '', ?)"
    s.store.execute(add, "waiting", "waiting", None)                              # not approved: holds nothing
    assert pilot_places(s.store, HARNESS, now) == (0, None)
    s.store.execute(add, "approved", "approved", None)                            # approved, not placed: a full term
    assert pilot_places(s.store, HARNESS, now) == (1, now + timedelta(weeks=2))
    s.store.execute("DELETE FROM pilots WHERE order_id='approved'")
    placed = now - timedelta(days=3)
    s.store.execute(add, "live", "live", placed.isoformat())                      # live, inside its term
    assert pilot_places(s.store, HARNESS, now) == (1, placed + timedelta(weeks=2))
    assert pilot_places(s.store, HARNESS, placed + timedelta(weeks=2)) == (0, None)   # its term is over


def test_a_second_yes_waits_for_the_place_is_told_when_and_is_ordered_when_it_frees(tmp_path, fake_models, serve):
    s = _open(tmp_path, fake_models, serve)
    _contacted(s, "p-dana", "p-ezra")
    _agree(s, "p-dana")
    _settle(s)
    dana = s.store.one("SELECT * FROM pilots WHERE person='p-dana'")
    assert dana["placed_at"]
    _agree(s, "p-ezra")
    _settle(s)
    [timer] = s.store.all("SELECT * FROM timers WHERE kind='pilot.signed'")
    assert parse(timer["due_at"]) == parse(dana["placed_at"]) + timedelta(weeks=2)
    assert not s.store.one("SELECT 1 FROM pilots WHERE person='p-ezra'")          # nothing ordered while it waits
    [told] = _mail(s, "p-ezra", "We run one pilot at a time")                      # through policy: the owner approved
    assert timer["due_at"][:10] in told["body"]

    s.clock.advance_to(timer["due_at"])
    _settle(s)
    assert s.store.one("SELECT state FROM pilots WHERE person='p-dana'")["state"] == "done"   # its term ended
    ezra = s.store.one("SELECT * FROM pilots WHERE person='p-ezra'")
    assert ezra["placed_at"] and ezra["placed_at"] >= timer["due_at"]
    assert {r["order_id"] for r in s.world.db.all("SELECT order_id FROM factory_orders")} == \
        {dana["order_id"], ezra["order_id"]}
    assert _over_capacity(s) == []
    assert s.people.get("p-ezra")["stage"] == "pilot_ordered"


def test_two_pilots_approved_at_once_one_is_placed_and_the_other_hears_its_new_date(tmp_path, fake_models, serve):
    s = _open(tmp_path, fake_models, serve)
    _contacted(s, "p-dana", "p-ezra")
    _agree(s, "p-dana")
    _agree(s, "p-ezra")
    _settle(s, approve=False)                                                      # both orders wait for the owner
    orders = s.world.db.all("SELECT key, payload FROM approvals WHERE kind='pilot_order' AND status='pending'")
    assert len(orders) == 2
    # the approval names the order it is for (the world's approval tool asks for "a ticket or an order id")
    assert all(json.loads(a["payload"])["order_id"].startswith("pilot-") for a in orders)
    for a in orders:                                                               # the owner says yes to both
        s.world.decide(a["key"], "approved")
    _settle(s)
    placed = s.store.all("SELECT person FROM pilots WHERE placed_at IS NOT NULL")
    assert len(placed) == 1 and len(s.world.db.all("SELECT 1 FROM factory_orders")) == 1
    other = ({"p-dana", "p-ezra"} - {placed[0]["person"]}).pop()
    assert s.store.one("SELECT state FROM pilots WHERE person=?", other)["state"] == "refused"
    assert _mail(s, other, "We run one pilot at a time")                           # told, not left to wonder
    assert s.store.one("SELECT 1 FROM timers WHERE kind='pilot.signed' AND subject=? AND state='pending'", other)
    assert _over_capacity(s) == []


def test_the_orders_status_reaches_the_customer_through_policy_only_when_it_moved(tmp_path, fake_models, serve):
    s = _open(tmp_path, fake_models, serve, lead_hours=12)                        # queued .. live over 12 hours
    _contacted(s, "p-dana")
    _agree(s, "p-dana")
    _settle(s)
    order = s.store.one("SELECT * FROM pilots WHERE person='p-dana'")
    seen, polls = [], 0
    for _ in range(16):
        s.clock.advance(hours=1)
        _settle(s)
        state = s.store.one("SELECT state FROM pilots WHERE order_id=?", order["order_id"])["state"]
        if not seen or seen[-1] != state:
            seen.append(state)
    polls = len(s.store.all("SELECT 1 FROM events WHERE kind='order.status'"))
    told = _mail(s, "p-dana", "your pilot order has moved")
    assert seen[-1] == "live" and len(seen) >= 3
    assert len(told) == len(seen) - (seen[0] == order["state"])                  # one message per move, none otherwise
    assert polls > len(told)                                                      # polls that found nothing new: silence
    assert all("nothing was built" in m["body"] for m in told)                    # only what the status says
    approved = [json.loads(r["payload"]).get("approval") for r in
                s.store.all("SELECT payload FROM outbox WHERE kind='send_message' AND key LIKE 'send:p-dana:update:%'")]
    assert all(a and a["by"] == "owner" for a in approved)                        # each one approved by the owner
