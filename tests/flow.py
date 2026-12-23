"""One prospect from new to a placed pilot order, driven from whatever state the files hold.

The market side plays its part once: the owner approves whatever waits, Dana replies once (wanting a call) and once
more (agreeing to a pilot), each under a fixed event id. Run again after a crash, `drive` carries on from the files;
what the market side already did it does not do again. The restart tests (tests/test_persistence.py and
tests/e2e_restart.sh) compare what a crashed and restarted run did with what an unbroken run did."""
from wiring import DANA

REPLY, PILOT = "mail-dana-1", "mail-dana-2"


def _received(s, event_id: str) -> bool:
    return bool(s.world.db.one("SELECT 1 FROM mail WHERE event_id=?", event_id))


async def drive(s, *, max_steps: int = 40) -> dict:
    if s.people.get("p-dana") is None:
        await s.dispatch.add_prospect(s.ports, "p-dana")
    for _ in range(max_steps):
        await s.dispatch.step(s.ports)
        acted = False
        for a in s.world.db.all("SELECT key FROM approvals WHERE status='pending' ORDER BY at, key"):
            s.world.decide(a["key"], "approved")
            acted = True
        sent = s.world.sent(DANA)
        if sent and not _received(s, REPLY):
            s.clock.advance(hours=4)
            s.world.receive(DANA, "Re: Your rule-change backlog", "Thanks, this is timely. Yes, a call would help.",
                            thread=sent[0]["thread"], event_id=REPLY)
            acted = True
        elif s.people.get("p-dana")["stage"] == "call_booked" and not _received(s, PILOT):
            s.clock.advance(hours=24)
            s.world.receive(DANA, "Re: Your rule-change backlog", "Good call. We agree to the pilot for three changes.",
                            thread=sent[0]["thread"], event_id=PILOT)
            acted = True
        if not acted and s.dispatch.quiet():
            break
    return effects(s)


def effects(s) -> dict:
    """What happened in the world and in our records: every effect by its key, with how many times it happened."""
    w = s.world.db
    count = lambda sql: {r["k"]: r["n"] for r in w.all(sql)}                                          # noqa: E731
    return {
        "mail": count("SELECT key AS k, COUNT(*) AS n FROM mail WHERE direction='out' GROUP BY key"),
        "mail_content": count("SELECT to_addr || ' ' || substr(body, 1, 50) AS k, COUNT(*) AS n FROM mail "
                              "WHERE direction='out' GROUP BY to_addr, body"),       # the same words twice, any key
        "bookings": count("SELECT key AS k, COUNT(*) AS n FROM bookings GROUP BY key"),
        "orders": count("SELECT order_id AS k, COUNT(*) AS n FROM factory_orders GROUP BY order_id"),
        "approvals": count("SELECT key AS k, COUNT(*) AS n FROM approvals GROUP BY key"),
        "owner_notes": count("SELECT key AS k, COUNT(*) AS n FROM owner_out GROUP BY key"),
        "outbox": {r["key"]: r["state"] for r in s.store.all("SELECT key, state FROM outbox ORDER BY key")},
        "stage": s.people.get("p-dana")["stage"],
        "messages": s.store.one("SELECT COUNT(*) AS n FROM messages WHERE subject='p-dana'")["n"],
    }


def problems(got: dict, want: dict) -> list[str]:
    """Duplicates (an effect twice) and losses (an effect of the unbroken run missing, or a row not finished)."""
    out = []
    for name in ("mail", "mail_content", "bookings", "orders", "approvals", "owner_notes"):
        out += [f"{name} {k} happened {n} times" for k, n in got[name].items() if n != 1]
        out += [f"{name} {k} is missing" for k in want[name] if k not in got[name]]
        out += [f"{name} {k} was not in the unbroken run" for k in got[name] if k not in want[name]]
    out += [f"outbox {k} ended {v}, not {want['outbox'].get(k)}" for k, v in got["outbox"].items()
            if v != want["outbox"].get(k)]
    out += [f"outbox {k} is missing" for k in want["outbox"] if k not in got["outbox"]]
    if got["stage"] != want["stage"]:
        out.append(f"stage {got['stage']}, not {want['stage']}")
    if got["messages"] != want["messages"]:
        out.append(f"{got['messages']} messages in the thread record, not {want['messages']}")
    return out
