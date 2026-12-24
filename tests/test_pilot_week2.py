"""T12: a signed pilot order reaches Week 2's own front door (delivery-harness@e1e8859, harness/frontdoor.py, in its own
process; tests/conftest.py), once, through a crash of ours, a duplicate event and a restart of the front door, and its
status is read by timer.

With no world in the order, Week 2's front door accepts and tracks it but builds nothing (Sim Hours' Check contract), so
its state stays `queued`: the poll finds nothing new and the customer is told nothing. A pilot's status reaching the
customer when it moves is tests/test_pilot.py, on the stand-in, which moves through Week 2's states on the clock."""
import pytest

from conftest import WEEK2_SECRET
from opagent import outbox as outbox_module
from test_pilot import _agree, _contacted, _mail, _settle
from wiring import System

import scripted_agents


class Crash(BaseException):
    """The process dies here: nothing after this point runs."""


def _open(path, models, door):
    return System(path, models, heartbeat=True, factory_url=door.url, factory_secret=WEEK2_SECRET)


def test_a_signed_pilot_reaches_week2s_front_door_once_through_a_crash_a_duplicate_and_its_restart(
        tmp_path, fake_models, week2_front_door, monkeypatch):
    door = week2_front_door
    models, _ = fake_models(scripted_agents.answer)
    s = _open(tmp_path / "op", models, door)
    _contacted(s, "p-dana")
    _agree(s, "p-dana")

    hit = []

    def crash(state, row):                     # we die just after the signed order reached the front door
        if (state, row["kind"]) == ("sent", "order_pilot") and not hit:
            hit.append(row["key"])
            raise Crash(row["key"])
    monkeypatch.setattr(outbox_module, "probe", crash)
    with pytest.raises(Crash):
        _settle(s)
    assert hit and len(door.orders()) == 1
    assert s.store.one("SELECT state FROM outbox WHERE kind='order_pilot'")["state"] == "sending"

    s = _open(tmp_path / "op", models, door)                # a new process on the same files
    _settle(s)
    [order] = door.orders()
    pilot = s.store.one("SELECT * FROM pilots")
    assert (order["order_id"], order["run_id"]) == (pilot["order_id"], "test")    # its run id kept: the same order
    assert s.store.one("SELECT state FROM outbox WHERE kind='order_pilot'")["state"] == "done"
    assert pilot["placed_at"] and s.people.get("p-dana")["stage"] == "pilot_ordered"

    s.inbox.emit("pilot:again", "pilot.signed", "p-dana", {"product": "delivery-harness"})    # the yes, once more
    _settle(s)
    assert len(door.orders()) == 1
    assert not s.world.db.all("SELECT 1 FROM approvals WHERE kind='pilot_order' AND status='pending'")
    assert not _mail(s, "p-dana", "We run one pilot at a time")                   # her own pilot is not in her way

    door.restart()                                                                 # the front door dies and comes back
    s.clock.advance(hours=2)                                                       # a poll falls due
    _settle(s)
    assert s.store.all("SELECT 1 FROM events WHERE kind='order.status' AND state='done'")
    pilot = s.store.one("SELECT * FROM pilots")
    assert pilot["state"] == "queued" and "nothing to build" in pilot["note"]       # what Week 2 says, kept
    assert not _mail(s, "p-dana", "your pilot order has moved")                    # nothing moved: nothing said
    [order] = door.orders()
    assert order["state"] == "queued"
