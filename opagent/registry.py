"""The registry's seed: owner and product entries as YAML files, each checked against its JSON schema.

An entry that fails its schema, or the cross-checks below, is never read by an agent (plan A2, T2). T3 adds the
versioned store that is the source of truth at run time; these files are its seed and its export.

Cross-checks a schema cannot express:
- a product's owner exists;
- claim, limit, objection and rule ids are unique within their entry;
- an objection cites only claims and limits its own product has;
- a pilot's maximum equals its price per unit times its units (no figure in the offer that the others do not imply).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parent.parent / "registry"
KINDS = {"owners": "owner", "products": "product"}      # folder -> schema; agents join in T8


@dataclass
class Seed:
    owners: dict[str, dict] = field(default_factory=dict)
    products: dict[str, dict] = field(default_factory=dict)
    files: dict[tuple[str, str], Path] = field(default_factory=dict)   # (kind, id) -> file

    def live_products(self) -> list[dict]:
        return [p for _, p in sorted(self.products.items()) if p["status"] == "live"]


def _schemas(root: Path) -> tuple[Registry, dict[str, dict]]:
    schemas = {p.name.split(".")[0]: json.loads(p.read_text()) for p in sorted((root / "schemas").glob("*.schema.json"))}
    registry = Registry().with_resources((s["$id"], Resource.from_contents(s)) for s in schemas.values())
    return registry, schemas


def load(root: Path = ROOT) -> Seed:
    """Every entry file, parsed. Does not validate: call `problems` for that."""
    seed = Seed()
    for folder in KINDS:
        for path in sorted((root / folder).glob("*.yaml")):
            body = yaml.safe_load(path.read_text())
            key = body.get("id") if isinstance(body, dict) else None
            getattr(seed, folder)[key or path.stem] = body
            seed.files[(folder, key or path.stem)] = path
    return seed


def problems(seed: Seed, root: Path = ROOT) -> list[str]:
    """Every reason an entry may not be read: schema errors first, then the cross-checks. Empty means valid."""
    registry, schemas = _schemas(root)
    out: list[str] = []
    for folder, schema in KINDS.items():
        validator = Draft202012Validator(schemas[schema], registry=registry)
        for key, body in getattr(seed, folder).items():
            name = seed.files.get((folder, key), key)
            for e in sorted(validator.iter_errors(body), key=lambda e: list(e.absolute_path)):
                where = "/".join(str(p) for p in e.absolute_path) or "(top)"
                out.append(f"{Path(name).name}: {where}: {e.message}")
    if out:
        return out
    for key, owner in seed.owners.items():
        out += _dupes(f"{key}.yaml rules", [r["id"] for r in owner["rules"]])
    for key, p in seed.products.items():
        name = f"{key}.yaml"
        if p["owner"] not in seed.owners:
            out.append(f"{name}: owner {p['owner']!r} has no owner entry")
        claims = [e["claim_id"] for e in p["evidence"]]
        limits = [lim["limit_id"] for lim in p["limits"]]
        out += _dupes(f"{name} claims", claims) + _dupes(f"{name} limits", limits) + _dupes(f"{name} objections", [o["id"] for o in p["objections"]])
        for o in p["objections"]:
            for c in o.get("evidence", []):
                if c not in claims:
                    out.append(f"{name}: objection {o['id']} cites claim {c}, which this product does not have")
            for lim in o.get("limits", []):
                if lim not in limits:
                    out.append(f"{name}: objection {o['id']} cites limit {lim}, which this product does not have")
        pilot = p["offer"].get("pilot")
        if pilot and abs(pilot["price_per_unit"] * pilot["max_units"] - pilot["max_total"]) > 1e-9:
            out.append(f"{name}: pilot max_total {pilot['max_total']} is not price_per_unit x max_units "
                       f"({pilot['price_per_unit']} x {pilot['max_units']})")
    return out


def sources(seed: Seed) -> list[tuple[str, str, dict[str, Any]]]:
    """Every evidence source in every product: (product id, claim or limit id, source)."""
    out = []
    for pid, p in sorted(seed.products.items()):
        for e in p["evidence"]:
            out += [(pid, e["claim_id"], s) for s in e["sources"]]
        for lim in p["limits"]:
            out += [(pid, lim["limit_id"], s) for s in lim["sources"]]
    return out


def source_url(s: dict) -> str:
    """The source on GitHub at its commit: a folder (path ending in /) as a tree, a file as a blob."""
    kind = "tree" if s["path"].endswith("/") else "blob"
    return f"https://github.com/{s['repo']}/{kind}/{s['commit']}/{s['path'].rstrip('/')}"


def _dupes(what: str, ids: list[str]) -> list[str]:
    seen, out = set(), []
    for i in ids:
        if i in seen:
            out.append(f"{what}: {i} appears twice")
        seen.add(i)
    return out
