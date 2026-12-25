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


# --- the world's own pages (T13, layer 2) ------------------------------------------------------------------------
#
# A Market Week world keeps its client's brief as policy pages (practice 2026-12-25): `owner-brief` (goal, measure,
# products with their prices), `written-rules` (the numbered rules) and `evidence-catalogue` (one line per evidence
# file, and what must never be claimed). They are read here into the session's registry: each product becomes an entry
# whose evidence is the catalogue's (so R6's claim check cites the world's own ids) and whose limits are what the
# catalogue says must not be claimed; the rules and the brief join the owner's brief text, which every agent reads.
# The owner's hours become the whole day: the world's calendar offers the slots, and its own rules name no hours.

PRODUCT_LINE = re.compile(r"^\s*-\s*([a-z0-9][a-z0-9-]*):\s*(.+)$")
MONEY = r"\$([\d,]+(?:\.\d+)?)"


def _dollars(text: str) -> float:
    return float(text.replace(",", ""))


def read_products(text: str) -> list[dict]:
    """The PRODUCTS lines of an owner-brief page: [{id, name, about, pilot, price, unit, terms}]."""
    out, inside = [], False
    for line in (text or "").splitlines():
        if re.match(r"^\s*PRODUCTS\s*:", line):
            inside = True
            continue
        if inside and re.match(r"^[A-Z][A-Z ]+:", line.strip()):
            break
        m = PRODUCT_LINE.match(line) if inside else None
        if not m:
            continue
        pid, rest = m.group(1), m.group(2)
        name = rest.split("(", 1)[0].split(".", 1)[0].strip()
        about = re.search(r"\(([^)]*)\)", rest)
        pilot = re.search(r"pilot price:\s*" + MONEY, rest, re.I)
        price = (re.search(r"full [^:.]*plan:\s*" + MONEY + r"(/\w+)?", rest, re.I)
                 or re.search(r"(?<!pilot )price:\s*" + MONEY + r"(/\w+)?", rest, re.I))
        out.append({"id": pid, "name": name, "about": about.group(1) if about else name, "line": rest.strip(),
                    "pilot": _dollars(pilot.group(1)) if pilot else None,
                    "price": _dollars(price.group(1)) if price else (_dollars(pilot.group(1)) if pilot else None),
                    "unit": ((price.group(2) or "").lstrip("/") or ("quarter" if "quarter" in price.group(0).lower()
                                                                   else "")) if price else ""})
    return [p for p in out if p["price"]]


def read_evidence(text: str) -> tuple[list[dict], list[str]]:
    """The evidence catalogue: ([{ref, text}], [what must not be claimed])."""
    ev, never = [], []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*-\s*([a-z0-9][a-z0-9._-]*):\s*(.+)$", line)
        if m:
            ev.append({"ref": m.group(1), "text": m.group(2).strip()})
        elif re.search(r"\b(do not|don't|never)\b", line, re.I) or "NOTE:" in line:
            never.append(line.strip(" -"))
    for e in ev:                                   # "NOTE: We do NOT hold ..." inside an evidence line
        if "NOTE:" in e["text"]:
            e["text"], note = e["text"].split("NOTE:", 1)
            e["text"] = e["text"].strip()
            never.append(note.strip())
    return ev, never


def world_product(p: dict, evidence: list[dict], never: list[str], page: dict, lead_time: str = "") -> dict:
    from .services.simhours import ref_to_claim
    src = {"world_page": "evidence-catalogue", "updated": str(page.get("updated") or "")}
    offer = {"currency": "USD", "unit": p["unit"] or "plan", "unit_definition": p["line"][:400], "price": p["price"],
             "approved_discounts": []}
    if p["pilot"]:
        offer["pilot"] = {"billing": "per_accepted_unit", "price_per_unit": p["pilot"], "max_units": 1, "weeks": 4,
                          "max_total": p["pilot"], "terms": "one pilot at the owner's pilot price; any discount needs "
                                                            "the owner's written approval"}
    return {
        "id": p["id"], "status": "live", "owner": OWNER, "name": p["name"],
        "delivers": {"outcome": p["about"], "for": "the accounts in the client's CRM",
                     "fit_signs": [f"wants {p['about']}"], "not_a_fit": never[:6]},
        "offer": offer,
        "evidence": [{"claim_id": ref_to_claim(e["ref"]), "text": e["text"],
                      "sources": [{**src, "world_ref": e["ref"]}], "measured": str(page.get("updated") or "")}
                     for e in evidence] or [{"claim_id": "EV-none", "text": "no evidence file", "sources": [src],
                                             "measured": ""}],
        "limits": [{"limit_id": f"NOT-{i + 1}", "text": t, "sources": [src]} for i, t in enumerate(never)]
        or [{"limit_id": "NOT-1", "text": "Claim nothing the evidence catalogue does not hold.", "sources": [src]}],
        "delivery_channel": {"kind": "simhours_crm", "settings": {"world_product_id": p["id"]}},
        "capacity": {"at_once": 6, "lead_time": lead_time or "a start week the customer names, confirmed by the owner"},
        "objections": [],
    }


SETUP_QUESTION = ("We are starting work on your sales pipeline. What do you need us to know that is not in the written "
                  "brief, rules and evidence pages: any requirement, limit, approval or date we must respect?")
ASKED = {SETUP_QUESTION}          # the question every one of the client's people is asked at the start: not repeated


def load_world(store, clock, pages: dict, answers: list[dict], run_id: str) -> dict:
    """The world's pages (and what the client's people answered when asked) into the session's registry."""
    notes: list[str] = []
    brief = pages.get("owner-brief") or next((p for k, p in pages.items() if "brief" in k), {}) or {}
    rules = pages.get("written-rules") or next((p for k, p in pages.items() if "rule" in k), {}) or {}
    cat = pages.get("evidence-catalogue") or next((p for k, p in pages.items() if "evidence" in k), {}) or {}
    evidence, never = read_evidence(cat.get("text", ""))
    for p in read_products(brief.get("text", "")):
        body = world_product(p, evidence, never, cat)
        registry.add(store, "product", p["id"], body, by="simhours", why=f"the world's owner brief, run {run_id}",
                     clock=clock)
        notes.append(f"product {p['id']}: {p['name']}, price {p['price']}" + (f", pilot {p['pilot']}" if p["pilot"]
                                                                                 else ""))
    told = "\n".join(f"- {a['who']}" + (f", asked: {a['question']}\n  " if a.get("question") not in ASKED else ": ")
                     + a["answer"] for a in answers if a.get("answer"))

    def edit(o: dict) -> None:
        # what is in no page comes first (the people's answers); the evidence catalogue is left to the offer, whose
        # claims and limits carry it: the owner section is cut for length from its end (context.py), and with the
        # catalogue in it the client's written rules were cut away (final, 2026-12-25)
        parts = [o.get("brief", {}).get("text", "")]
        if told:
            parts.append("What the client's own people told us, asked what we must know beyond their pages:\n" + told)
        for title, page in (("The client's brief page", brief), ("The client's written rules", rules)):
            if page.get("text"):
                parts.append(f"{title} ({page.get('id', '')}, updated {page.get('updated', '?')}):\n{page['text']}")
        o.setdefault("brief", {"text": "", "run_id": run_id, "received_at": clock.iso(), "source": "simhours_world"})
        o["brief"]["text"] = "\n\n".join(x for x in parts if x)
        o["availability"] = {"utc_offset": "+00:00", "windows": [{"days": ["mon", "tue", "wed", "thu", "fri", "sat",
                                                                           "sun"], "from": "00:00", "to": "23:59"}],
                             "call_minutes": o.get("availability", {}).get("call_minutes", 30)}
        # The client's owner decides only exceptions ("An order at the price in force does not need my approval
        # unless one of my rules asks for it", practice 2026-12-25): nothing goes on their list. An order at the price
        # in force is placed and told (R8); a message sends with notice (R7 at 0), and a price in a message must
        # still be the product's price in force (R5's figure check refuses any other).
        o["approves"] = [{"what": "exception", "up_to_usd": None,
                          "why": "the client's owner decides only exceptions: a price, discount, start date or "
                                 "capability outside what their pages allow"}]
        # R8 was about the seed's product and went with it (load_brief): the client's own, for every product
        o["rules"] = [r for r in o["rules"] if "capacity_from" not in (r.get("params") or {})] + [{
            "id": "R8", "text": "A pilot order at the price in force, within the product's capacity, is placed and the "
                                "owner told; the owner decides only exceptions.",
            "scope": {"kind": "business"}, "owner": o["id"], "since": clock.iso()[:10], "enforced_by": ["gate"],
            "tier": "act_notify", "params": {"capacity_from": "product.capacity.at_once",
                                             "at_price_in_force": "act_notify"},
            "source": {"kind": "owner_brief", "at": clock.iso()[:10]}}]
        o["rules"].sort(key=lambda r: int(r["id"][1:]))
        for r in o["rules"]:
            if r["id"] == "R5":
                r["text"] = ("Quote only the prices in force (the client's R1): every figure in a message must equal "
                             "the product entry's current price; any other figure is refused.")
                r["tier"], r["params"] = "never", {"figures_must_match": "product_entry"}
            if "after_clean_approvals" in (r.get("params") or {}):
                r["text"] = ("The client's rules ask for no approval of messages: each message sends with notice to "
                             "the owner's team chat.")
                r["scope"], r["tier"] = {"kind": "business"}, "act_notify"
                r["params"] = {"after_clean_approvals": 0, "then": "act_notify", "reset_on": ["edit", "refusal"]}
    owner = registry.change(store, "owner", OWNER, edit, by="simhours", why=f"the world's pages, run {run_id}",
                            clock=clock)
    notes.append(f"owner v{owner['version']}: the world's brief, rules and evidence pages, {len(answers)} answers; "
                 "hours are the world calendar's")
    return {"owner_version": owner["version"], "notes": notes}


def company_size_floor(payload: dict) -> int | None:
    """The company size under which the owner decides each contact or order (an `owner.changed` field, or its words:
    "no outreach or pilot order may proceed for companies under 10 people without ... approval", final 2026-12-25)."""
    if payload.get("min_free_company_size") is not None:
        return int(payload["min_free_company_size"])
    words = str(payload.get("new_rule") or payload.get("text") or "")
    m = re.search(r"\b(?:under|below|fewer than|less than|smaller than)\s+(\d+)\s*(?:people|persons?|employees|staff|"
                  r"seats|headcount)", words, re.I)
    return int(m.group(1)) if m else None


def owner_change(store, clock, payload: dict, run_id: str) -> list[str]:
    """An `owner.changed` event: a new price for a product, and the owner's words, from now on (the world's R11)."""
    notes = []
    pid, cents = payload.get("product_id"), payload.get("new_pilot_price_cents") or payload.get("min_price_cents")
    if pid and cents and registry.current(store, "product", pid):
        dollars = round(int(cents) / 100, 2)

        def price(b: dict) -> None:
            pilot = b["offer"].get("pilot")
            if pilot:
                pilot["price_per_unit"] = dollars
                pilot["max_total"] = round(dollars * pilot["max_units"], 2)
            else:
                b["offer"]["price"] = dollars
        p = registry.change(store, "product", pid, price, by="owner", why=f"owner.changed in run {run_id}: "
                            f"{payload.get('new_rule') or json.dumps(payload)[:200]}", clock=clock)
        notes.append(f"product {pid} v{p['version']}: pilot price {dollars}")
    words = payload.get("new_rule") or payload.get("text") or json.dumps(payload, sort_keys=True)

    floor = company_size_floor(payload)

    def edit(o: dict) -> None:
        # first, so no cut for length (context.py) can drop it; it overrides what the pages below say
        if o.get("brief"):
            o["brief"]["text"] = (f"Owner change ({clock.iso()[:10]}), in force from now, over the pages below: "
                                  f"{words}\n\n" + o["brief"]["text"])
        if floor:          # held by the gate, not left to a model's reading: each contact or order waits for the owner
            o["rules"] = [r for r in o["rules"] if "approve_below_company_size" not in (r.get("params") or {})]
            rid = f"R{max(int(r['id'][1:]) for r in o['rules']) + 1}"
            o["rules"].append({
                "id": rid, "text": f"From {clock.iso()[:10]}, the owner's change: {' '.join(str(words).split())}"[:1000],
                "scope": {"kind": "business"}, "owner": o["id"], "since": clock.iso()[:10], "enforced_by": ["gate"],
                "tier": "approve", "params": {"approve_below_company_size": floor},
                "source": {"kind": "owner_brief", "at": clock.iso()[:10]}})
    owner = registry.change(store, "owner", OWNER, edit, by="owner", why=f"owner.changed in run {run_id}", clock=clock)
    notes.append(f"owner v{owner['version']}: {str(words)[:160]}")
    return notes
