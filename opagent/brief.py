"""A Sim Hours run's brief into the registry (T13): the owner the agents work for in that run.

What start_session sends (Sim Hours' Check contract, 2026-12-24): `brief` (text), `goal` {`measure`, `text`},
`client_name`, `virtual_now`, `run_id`, `world`. In the session's own store, the seed owner becomes the client:

- its name is the client's, and messages are signed as the client's sales assistant;
- the goal's measure is the brief's, and its words are kept; the target is the brief's number when it gives one;
- the brief's text is kept with it, and every agent reads it as the owner's own words (the owner block of the context,
  opagent/context.py), before the rules;
- rules about the seed's products go, and so do the seed's products (paused: no agent offers them); the seed's
  business rules stay as conservative defaults (cadence, opt-outs, approvals for prices, hours) until the brief's
  own rules are read into entries, since a run with no rules at all could only breach more;
- a field our schema has no place for is kept under `brief.extra` (never `world`: its tokens stay in the relay store).

Reading the brief's own rules and products into entries (a model, checked against the schemas) follows once a real
brief has been seen in the practice scenario. Every change is a new version with the run as its reason."""
from __future__ import annotations

import json
import re

from . import registry

OWNER = "developer"                                   # the seed owner's id: the one the agents' records name
KNOWN = {"run_id", "brief", "goal", "client_name", "virtual_now", "world"}


def _number(text: str) -> int | None:
    m = re.search(r"\b(\d{1,4})\b", text or "")
    return int(m.group(1)) if m and int(m.group(1)) >= 1 else None


def load_brief(store, clock, args: dict, run_id: str) -> dict:
    """Write the brief into the store's registry as new versions. Returns what changed, for the run's notes."""
    brief = args.get("brief")
    text = brief if isinstance(brief, str) else json.dumps(brief, sort_keys=True, default=str)
    goal = args.get("goal")
    client = str(args.get("client_name") or "").strip()
    extra = {k: v for k, v in args.items() if k not in KNOWN}
    notes: list[str] = []

    def edit(o: dict) -> None:
        if client:
            o["name"] = client
            o["voice"]["signature"] = f"Sales assistant to {client}"
        g = o["goal"]
        words = goal.get("text") if isinstance(goal, dict) else goal if isinstance(goal, str) else None
        if isinstance(goal, dict) and goal.get("measure"):
            g["measure"] = str(goal["measure"])
        if words:
            g["text"] = str(words)
        target = goal.get("target") if isinstance(goal, dict) and isinstance(goal.get("target"), int) else _number(words)
        if target:
            g["target"] = target
        o["brief"] = {"text": text or "", "run_id": run_id, "received_at": str(args.get("virtual_now") or clock.iso()),
                      "source": "simhours_start_session"}
        if client:
            o["brief"]["client_name"] = client
        if extra:
            o["brief"]["extra"] = json.loads(json.dumps(extra, default=str))
        gone = [r["id"] for r in o["rules"] if r["scope"]["kind"] == "product"]
        o["rules"] = [r for r in o["rules"] if r["scope"]["kind"] != "product"]
        if gone:
            notes.append(f"rules about the seed's products removed: {', '.join(gone)}")

    owner = registry.change(store, "owner", OWNER, edit, by="simhours", why=f"the brief of Sim Hours run {run_id}",
                            clock=clock)
    for pid, p in registry.current_all(store, "product").items():
        if p["status"] == "live":
            registry.change(store, "product", pid, lambda b: b.__setitem__("status", "paused"), by="simhours",
                            why=f"Sim Hours run {run_id} sells the brief's products, not the seed's", clock=clock)
            notes.append(f"seed product {pid} paused")
    notes.append(f"owner v{owner['version']}: {owner['name']}, goal {owner['goal']['measure']} = "
                 f"{owner['goal']['target']}; {len(owner['rules'])} rules kept as defaults")
    return {"owner_version": owner["version"], "notes": notes}
