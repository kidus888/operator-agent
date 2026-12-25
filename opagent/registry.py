"""The registry's seed: owner, product and agent entries as YAML files, each checked against its JSON schema.

An entry that fails its schema, or the cross-checks below, is never read by an agent (plan A2, T2). T3 adds the
versioned store that is the source of truth at run time; these files are its seed and its export.

Cross-checks a schema cannot express:
- a product's owner exists;
- claim, limit, objection and rule ids are unique within their entry;
- an objection cites only claims and limits its own product has;
- a pilot's maximum equals its price per unit times its units (no figure in the offer that the others do not imply);
- an agent extends an abstract base that exists, without a cycle; once resolved, a runnable agent has everything the
  executor needs, its instructions and skills exist, its route is in config/models.yaml, its context recipe passes
  `context.check_recipe` against its memory scopes, and write_memory writes only scopes the record may write.

Agents inherit (`resolve`): a child changes only what differs. Tools merge by name, `model` by key; `exclude`, `evals`
and `skills` are the union of the base's and the child's, so a base's exclusion or eval can never be dropped.

At run time the store holds every version of every entry (`seed_store`, `change`, `rollback`): a change is validated
together with every other current entry and appended as the next version, the old one marked `replaced_by`; nothing is
ever rewritten. `export` writes the current versions back to YAML, and `versions_used` is what each message records.
"""
from __future__ import annotations

import copy
import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from datetime import date
from typing import Any, Callable

import yaml
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parent.parent / "registry"
KINDS = {"owners": "owner", "products": "product", "agents": "agent"}      # folder -> schema
RUNNABLE = ("role", "instructions", "model", "tools", "context_recipe", "memory", "triggers")
MODEL_KEYS = ("route", "max_tokens_step", "cost_cap_day_usd", "max_turns")


@dataclass
class Seed:
    owners: dict[str, dict] = field(default_factory=dict)
    products: dict[str, dict] = field(default_factory=dict)
    agents: dict[str, dict] = field(default_factory=dict)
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
    out += _agent_problems(seed.agents, root)
    return out


def resolve(agents: dict[str, dict], key: str, _chain: tuple[str, ...] = ()) -> dict:
    """An agent with everything it inherits. `base_versions` records the version of each base it came through."""
    if key not in agents:
        raise RegistryError([f"no agent entry {key!r}"])
    if key in _chain:
        raise RegistryError([f"agent {key}: extends itself through {' -> '.join(_chain + (key,))}"])
    body = agents[key]
    if not body.get("extends"):
        out = copy.deepcopy(body)
        out["base_versions"] = {}
        out["abstract"] = bool(body.get("abstract"))
        return out
    base = resolve(agents, body["extends"], _chain + (key,))
    out = copy.deepcopy(base)
    out["base_versions"] = {**base["base_versions"], base["id"]: base["version"]}
    for k, v in body.items():
        if k == "tools":
            tools = {t["name"]: t for t in base.get("tools", [])}
            tools.update({t["name"]: copy.deepcopy(t) for t in v})
            out["tools"] = list(tools.values())
        elif k == "model":
            out["model"] = {**base.get("model", {}), **v}
        elif k == "context_recipe":
            out["context_recipe"] = {
                "sections": copy.deepcopy(v.get("sections") or base.get("context_recipe", {}).get("sections", [])),
                "exclude": list(dict.fromkeys(base.get("context_recipe", {}).get("exclude", []) + v.get("exclude", [])))}
        elif k in ("evals", "skills"):
            out[k] = list(dict.fromkeys(base.get(k, []) + v))
        else:
            out[k] = copy.deepcopy(v)
    out["abstract"] = bool(body.get("abstract"))
    return out


def _agent_problems(agents: dict[str, dict], root: Path) -> list[str]:
    from .context import check_recipe            # context reads the registry; import here to avoid a cycle
    out: list[str] = []
    repo = ROOT.parent              # prompts, skills and the model routes are the code's, wherever the registry is read from
    routes = set((yaml.safe_load((repo / "config" / "models.yaml").read_text()) or {}).get("routes", {}))
    for key, a in agents.items():
        name = f"{key}.yaml"
        if a.get("extends") and a["extends"] not in agents:
            out.append(f"{name}: extends {a['extends']!r}, which has no agent entry")
            continue
        if a.get("extends") and not agents[a["extends"]].get("abstract"):
            out.append(f"{name}: extends {a['extends']!r}, which is not abstract (only a base may be extended)")
        try:
            r = resolve(agents, key)
        except RegistryError as e:
            out += [f"{name}: {p}" for p in e.problems]
            continue
        out += _dupes(f"{name} tools", [t["name"] for t in r.get("tools", [])])
        if r["abstract"]:
            continue
        missing = [f for f in RUNNABLE if f not in r] + [f"model.{f}" for f in MODEL_KEYS if f not in r.get("model", {})]
        if missing:
            out.append(f"{name}: a runnable agent needs {', '.join(missing)} (its own or a base's)")
            continue
        if not (repo / r["instructions"]).is_file():
            out.append(f"{name}: instructions {r['instructions']} does not exist")
        for sk in r.get("skills", []):
            if not (repo / "skills" / f"{sk}.md").is_file():
                out.append(f"{name}: skill {sk} has no file skills/{sk}.md")
        if r["model"]["route"] not in routes:
            out.append(f"{name}: route {r['model']['route']!r} is not in config/models.yaml ({sorted(routes)})")
        out += [f"{name}: {p}" for p in check_recipe(r["context_recipe"], r["memory"])]
        for t in r["tools"]:
            if t["name"] == "write_memory" and not set(t.get("scopes", [])) <= set(r["memory"]["writes"]):
                out.append(f"{name}: write_memory scopes {t.get('scopes')} go beyond memory.writes {r['memory']['writes']}")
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


# --- the versioned registry in the store (T3) ---------------------------------------------------------------------

FOLDER = {kind: folder for folder, kind in KINDS.items()}      # owner -> owners


class RegistryError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def digest(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def current(store, kind: str, key: str) -> dict | None:
    row = store.one("SELECT body FROM registry WHERE kind=? AND id=? AND replaced_by IS NULL", kind, key)
    return json.loads(row["body"]) if row else None


def agent(store, key: str) -> dict:
    """An agent's current version with everything it inherits, as the executor runs it."""
    return resolve(current_all(store, "agent"), key)


def current_all(store, kind: str) -> dict[str, dict]:
    rows = store.all("SELECT id, body FROM registry WHERE kind=? AND replaced_by IS NULL ORDER BY id", kind)
    return {r["id"]: json.loads(r["body"]) for r in rows}


def history(store, kind: str, key: str) -> list[dict]:
    """Every version of one entry, oldest first, each with who made it, why, when and what replaced it."""
    rows = store.all("SELECT version, by, why, at_virtual, hash, replaced_by, body FROM registry "
                     "WHERE kind=? AND id=? ORDER BY version", kind, key)
    return [{**r, "body": json.loads(r["body"])} for r in rows]


def as_seed(store) -> Seed:
    """The current version of every entry, in the shape `problems` checks."""
    return Seed(**{folder: current_all(store, kind) for folder, kind in KINDS.items()})


def versions_used(store, *refs: tuple[str, str]) -> dict[str, int]:
    """{"kind:id": version} for the given entries, or for every current entry: stamped on each message (plan A2)."""
    if refs:
        out = {}
        for kind, key in refs:
            row = store.one("SELECT version FROM registry WHERE kind=? AND id=? AND replaced_by IS NULL", kind, key)
            if row is None:
                raise RegistryError([f"no {kind} entry {key!r}"])
            out[f"{kind}:{key}"] = row["version"]
        return out
    rows = store.all("SELECT kind, id, version FROM registry WHERE replaced_by IS NULL ORDER BY kind, id")
    return {f"{r['kind']}:{r['id']}": r["version"] for r in rows}


def seed_store(store, seed: Seed | None = None, root: Path = ROOT, clock=None) -> list[str]:
    """Bring the files into the store. An entry the store lacks, or whose file has a higher version, is added; a file
    whose version the store already has must match it exactly, so an edit made without a new version number is refused
    rather than lost. A file older than the store is left alone (`export` brings the files up to date)."""
    seed = seed or load(root)
    bad = problems(seed, root)
    if bad:
        raise RegistryError(bad)
    added = []
    with store.tx():
        for folder, kind in KINDS.items():
            for key, body in getattr(seed, folder).items():
                have = store.one("SELECT version, hash FROM registry WHERE kind=? AND id=? AND replaced_by IS NULL", kind, key)
                if have and body["version"] < have["version"]:
                    continue
                if have and body["version"] == have["version"]:
                    if have["hash"] != digest(body):
                        raise RegistryError([f"{kind} {key} v{body['version']}: the file differs from the stored "
                                             "version; give the change a new version number"])
                    continue
                last = body["lineage"][-1] if body.get("lineage") else {}
                _insert(store, kind, key, body, by="seed", why=last.get("why", "seed"), clock=clock)
                added.append(f"{kind}:{key} v{body['version']}")
    return added


def change(store, kind: str, key: str, edit: Callable[[dict], object], *, by: str, why: str,
           clock=None, root: Path = ROOT) -> dict:
    """Make the next version of one entry: `edit` changes a copy of the current body in place (what it returns is
    ignored). The result is checked with every other current entry; on any problem RegistryError is raised and nothing is stored. An edit
    that changes nothing makes no version. Returns the current body afterwards."""
    with store.tx():
        cur = current(store, kind, key)
        if cur is None:
            raise RegistryError([f"no {kind} entry {key!r}"])
        body = copy.deepcopy(cur)
        edit(body)
        return _append(store, kind, key, body, cur, by=by, why=why, clock=clock, root=root)


def add(store, kind: str, key: str, body: dict, *, by: str, why: str, clock=None, root: Path = ROOT) -> dict:
    """A new entry (version 1), checked with every other current entry like a change; an entry that exists already
    gets `body` as its next version instead (T13: a Sim Hours session's products, read from the world's pages)."""
    with store.tx():
        if current(store, kind, key) is not None:
            def replace(b: dict) -> None:
                lineage = b["lineage"]
                b.clear()
                b.update(copy.deepcopy(body), id=key, lineage=lineage)
            return change(store, kind, key, replace, by=by, why=why, clock=clock, root=root)
        at = clock.iso() if clock is not None else date.today().isoformat()
        body = {**copy.deepcopy(body), "id": key, "version": 1, "lineage": [{"version": 1, "by": by, "at": at, "why": why}]}
        seed = as_seed(store)
        getattr(seed, FOLDER[kind])[key] = body
        bad = problems(seed, root)
        if bad:
            raise RegistryError(bad)
        _insert(store, kind, key, body, by=by, why=why, clock=clock)
        return body


def rollback(store, kind: str, key: str, to_version: int, *, by: str, why: str, clock=None, root: Path = ROOT) -> dict:
    """A new version whose content is that of `to_version`; the versions between stay in the history."""
    with store.tx():
        cur = current(store, kind, key)
        old = store.one("SELECT body FROM registry WHERE kind=? AND id=? AND version=?", kind, key, to_version)
        if cur is None or old is None:
            raise RegistryError([f"no {kind} entry {key!r} v{to_version}"])
        body = json.loads(old["body"])
        body["lineage"] = cur["lineage"]
        return _append(store, kind, key, body, cur, by=by, why=f"rollback to v{to_version}: {why}", clock=clock, root=root)


def export(store, root: Path) -> list[Path]:
    """Write the current version of every entry to `root/<owners|products|agents>/<id>.yaml`."""
    out = []
    for folder, kind in KINDS.items():
        (root / folder).mkdir(parents=True, exist_ok=True)
        for key, body in current_all(store, kind).items():
            path = root / folder / f"{key}.yaml"
            path.write_text(f"# Exported from the store: {kind} {key} v{body['version']}. Seed files keep their comments;\n"
                            "# this file is the stored version as data.\n"
                            + yaml.safe_dump(body, sort_keys=False, allow_unicode=True, width=118))
            out.append(path)
    return out


def _append(store, kind, key, body, cur, *, by, why, clock, root) -> dict:
    if body.get("id") != key:
        raise RegistryError([f"{kind} {key}: an entry's id cannot change (got {body.get('id')!r})"])
    strip = lambda b: {k: v for k, v in b.items() if k not in ("version", "lineage")}    # noqa: E731
    if digest(strip(body)) == digest(strip(cur)):
        return cur
    version = cur["version"] + 1
    at = clock.iso() if clock is not None else date.today().isoformat()
    body["version"] = version
    body["lineage"] = list(body.get("lineage", [])) + [{"version": version, "by": by, "at": at, "why": why}]
    seed = as_seed(store)
    getattr(seed, FOLDER[kind])[key] = body
    bad = problems(seed, root)
    if bad:
        raise RegistryError(bad)
    _insert(store, kind, key, body, by=by, why=why, clock=clock)
    return body


def _insert(store, kind, key, body, *, by, why, clock) -> None:
    h, at_virtual, now = digest(body), (clock.iso() if clock is not None else None), time.time()
    with store.tx():
        store.execute("UPDATE registry SET replaced_by=? WHERE kind=? AND id=? AND replaced_by IS NULL",
                      body["version"], kind, key)
        store.execute("INSERT INTO registry (kind, id, version, body, hash, by, why, at_virtual, created, replaced_by) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                      kind, key, body["version"], json.dumps(body, sort_keys=True), h, by, why, at_virtual, now)
        store.mirror("registry", {"kind": kind, "id": key, "version": body["version"], "hash": h, "by": by,
                                  "why": why, "at_virtual": at_virtual, "created": round(now, 3), "body": body})
