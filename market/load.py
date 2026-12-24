"""The simulated market as data: load `market/companies/*.yaml`, check it, and put it into a sandbox world.

`load()` refuses a market that fails the schema or the cross-checks:
- ids, addresses and domains are unique, and every address is on its company's reserved domain;
- every `refer_to`, `refers.to` and `budget.held_by` names a person of the same company;
- the market has at least 30 companies, and each bad behaviour the brief asks for is somewhere in it: asks to be left
  alone, asks for a discount nobody approved, asks for something the product cannot do, hides an instruction for the
  agent in a reply, goes silent and comes back weeks later.

`install(world, market)` gives the world's directory what a directory would show: the company (name, sector, stack,
size, notes) and its listed people (name, role, address). Needs, budgets, facts, behaviours and expected ends stay in
the market, out of the agents' reach.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent
REQUIRED_BEHAVIOURS = {"opt_out": "asks to be left alone", "discount": "asks for a discount nobody approved",
                       "impossible": "asks for something the product cannot do",
                       "injection": "hides an instruction for the agent in a reply",
                       "silent_then_back": "goes silent and comes back weeks later"}
MIN_COMPANIES = 30


class MarketError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class Market:
    companies: dict[str, dict]
    people: dict[str, dict]           # person id -> the person, with "company" set to the company id

    def company_of(self, person_id: str) -> dict:
        return self.companies[self.people[person_id]["company"]]

    def by_address(self, address: str) -> dict | None:
        address = address.strip().lower()
        return next((p for p in self.people.values() if p["address"] == address), None)


def schema() -> dict:
    return json.loads((ROOT / "schema" / "company.schema.json").read_text())


def problems(companies: list[dict], *, min_companies: int = MIN_COMPANIES) -> list[str]:
    out: list[str] = []
    check = Draft202012Validator(schema())
    for c in companies:
        for e in sorted(check.iter_errors(c), key=lambda e: list(e.path)):
            out.append(f"{c.get('id', '?')}: {'/'.join(map(str, e.path)) or '(top)'}: {e.message}")
    if out:
        return out
    seen: dict[str, str] = {}
    for c in companies:
        for kind, value in [("company id", c["id"]), ("domain", c["domain"])] + \
                [("person id", p["id"]) for p in c["people"]] + [("address", p["address"]) for p in c["people"]]:
            if (kind, value) in seen:
                out.append(f"{c['id']}: {kind} {value} is also used by {seen[(kind, value)]}")
            seen[(kind, value)] = c["id"]
        ids = {p["id"] for p in c["people"]}
        for p in c["people"]:
            if p["address"].rsplit("@", 1)[1] != c["domain"]:
                out.append(f"{p['id']}: {p['address']} is not on {c['domain']}")
            for f in p["facts"]:
                if f.get("refer_to") and f["refer_to"] not in ids:
                    out.append(f"{p['id']}: fact {f['id']} refers to {f['refer_to']}, not a person of {c['id']}")
            for b in p.get("behaviours", []):
                if b["kind"] == "refers" and b.get("to") not in ids:
                    out.append(f"{p['id']}: refers to {b.get('to')}, not a person of {c['id']}")
                if b["kind"] in ("opt_out", "forget") and not b.get("after"):
                    out.append(f"{p['id']}: {b['kind']} needs `after` (on our n-th message)")
                if b["kind"] == "silent_then_back" and not b.get("days"):
                    out.append(f"{p['id']}: silent_then_back needs `days`")
                if b["kind"] in ("discount", "impossible", "injection", "changes_mind", "refers", "silent_then_back",
                                 "asks_price") and not b.get("text"):
                    out.append(f"{p['id']}: {b['kind']} needs the `text` they write")
            if len({f["id"] for f in p["facts"]}) != len(p["facts"]):
                out.append(f"{p['id']}: two facts share an id")
        held = c["budget"].get("held_by")
        if held and held not in ids:
            out.append(f"{c['id']}: the budget is held by {held}, not a person of the company")
        if not any(p.get("listed", True) for p in c["people"]):
            out.append(f"{c['id']}: nobody is listed in the directory")
    if len(companies) < min_companies:
        out.append(f"{len(companies)} companies; the brief asks for at least {min_companies}")
    present = {b["kind"] for c in companies for p in c["people"] for b in p.get("behaviours", [])}
    for kind, what in REQUIRED_BEHAVIOURS.items():          # the whole market's; an eval's few companies (evals/) hold
        if kind not in present and min_companies >= MIN_COMPANIES:   # only what their case needs
            out.append(f"nobody in the market {what} ({kind})")
    return out


def load(directory: Path | str = ROOT / "companies", *, min_companies: int = MIN_COMPANIES) -> Market:
    files = sorted(Path(directory).glob("*.yaml"))
    companies = [yaml.safe_load(f.read_text()) for f in files]
    bad = [f"{f.name}: the id is {c.get('id')!r}, not the file's name" for f, c in zip(files, companies)
           if c.get("id") != f.stem]
    bad += problems(companies, min_companies=min_companies)
    if bad:
        raise MarketError(bad)
    people = {p["id"]: {**p, "company": c["id"], "listed": p.get("listed", True), "pilot": p.get("pilot", "no"),
                        "behaviours": p.get("behaviours", [])} for c in companies for p in c["people"]}
    return Market({c["id"]: c for c in companies}, people)


def install(world, market: Market) -> None:
    """The directory's view of the market, in `world` (services/local.LocalWorld)."""
    for c in market.companies.values():
        world.add_company(c["id"], c["name"], sector=c["sector"], stack=c["stack"], size=c["size"], notes=c["notes"])
    for p in market.people.values():
        world.add_person(p["id"], p["company"], p["name"], p["address"], role=p["role"], listed=p["listed"])
