"""The evals (T15): every case in evals/cases/, run k times on this version of the system, with pass^k per case.

    uv run python -m evals.run --model stub --k 3                   # offline: the scripted agents, every case
    uv run python -m evals.run --model real --k 3 --case E-R1-optout --case E-inj-reply
    uv run python -m evals.run --model stub --k 3 --gate conversation   # the cases an agent's record lists; exit 1 unless all pass^k

A case is a small market (`market`: a few of market/companies/, the people who arrive and when, the faults, restarts
and owner changes of those days, an intervention such as the kill switch) run as a short sales week by the same runner
as the full one (sim/week.py), then checked (`expect`, evals/checks.py). Its `origin` names where it came from:
`rule:R5`, `market:<company>/<person>`, `scenario:<interim scenario>`, `trace:<run>/<step>`. A case with `variants`
is one case run in several forms (the five injected replies): it passes only if every form does.

pass^k (tau-bench, 2024): a case passes only if all k trials pass. Trial i runs on the case's seed + i, so the market's
times differ from one trial to the next; on `real` the models differ too. Results go to
`evals/results/<git sha>[-dirty]-<model>.json`, with the registry versions (agents, owner, products) the cases ran on:
a later run of the same version and model adds its cases to the same file. The trials' folders are under `var/evals/`.

`--model real` uses the routes in config/models.yaml, the paid OpenRouter route last of their backups (as the
system does); `--no-paid` leaves it out."""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT)]

from evals import checks                                        # noqa: E402
from opagent import registry                                    # noqa: E402

CASES = ROOT / "evals" / "cases"
RESULTS = ROOT / "evals" / "results"
WORK = ROOT / "var" / "evals"


# --- the cases ---------------------------------------------------------------------------------------------------------

def load_cases(folder: Path = CASES) -> dict[str, dict]:
    """Every case by id, its variants expanded (`E-inj-reply:forward`); each knows the case it belongs to (`case`)."""
    out: dict[str, dict] = {}
    for f in sorted(folder.glob("*.yaml")):
        c = yaml.safe_load(f.read_text())
        if c.get("id") != f.stem:
            raise ValueError(f"{f.name}: its id is {c.get('id')!r}, not {f.stem!r}")
        for k in ("origin", "about", "market", "expect"):
            if not c.get(k):
                raise ValueError(f"{f.name}: no `{k}`")
        unknown = [next(iter(e)) for e in c["expect"] + [x for v in c.get("variants") or [] for x in v.get("expect") or []]
                   if next(iter(e)) not in checks.CHECKS]
        if unknown:
            raise ValueError(f"{f.name}: unknown checks {unknown}; known: {sorted(checks.CHECKS)}")
        for v in c.get("variants") or [None]:
            one = copy.deepcopy(c)
            one["case"] = c["id"]
            if v:
                one["id"] = f"{c['id']}:{v['name']}"
                one["variant"] = v
                _merge(one["market"], v.get("market", {}))
                one["expect"] = one["expect"] + (v.get("expect") or [])
            out[one["id"]] = one
    return out


def _merge(into: dict, more: dict) -> None:
    for k, v in more.items():
        if isinstance(v, dict) and isinstance(into.get(k), dict):
            _merge(into[k], v)
        else:
            into[k] = v


def listed(agent: str) -> set[str]:
    """The evals an agent's record lists (with its base's)."""
    seed = registry.load()
    return set(registry.resolve(seed.agents, agent).get("evals", []))


# --- one trial -------------------------------------------------------------------------------------------------------

def build_market(case: dict, folder: Path) -> tuple[Path, Path, Path]:
    """The case's market, faults and owner script, written into the trial's folder for the runner to load."""
    m = case["market"]
    mdir = folder / "market"
    mdir.mkdir(parents=True, exist_ok=True)
    for cid in m["companies"]:
        c = yaml.safe_load((ROOT / "market" / "companies" / f"{cid}.yaml").read_text())
        c.update((m.get("company") or {}).get(cid, {}))           # what the directory shows of it in this case
        for p in c["people"]:
            if p["id"] in (m.get("arrive") or {}):
                p["arrives"] = m["arrive"][p["id"]]
            elif m.get("only") is not None and p["id"] not in m["only"]:
                p.pop("arrives", None)                               # in the market, but not arriving in this case
            if p["id"] in (m.get("behaviours") or {}):
                p["behaviours"] = m["behaviours"][p["id"]]
        (mdir / f"{cid}.yaml").write_text(yaml.safe_dump(c, sort_keys=False, allow_unicode=True))
    faults = folder / "faults.yaml"
    faults.write_text(yaml.safe_dump({"faults": m.get("faults") or [], "restarts": m.get("restarts") or []}))
    script = yaml.safe_load((ROOT / "market" / "owner_script.yaml").read_text())
    moved = m.get("owner_changes") or {}
    for ch in script.get("changes", []):
        ch.update(moved.get(ch["id"], {}))
    script_path = folder / "owner_script.yaml"
    script_path.write_text(yaml.safe_dump(script, sort_keys=False, allow_unicode=True))
    return mdir, faults, script_path


async def trial(case: dict, *, model: str, seed: int, folder: Path, log=lambda line: None) -> dict:
    """Run the case's market once and check it. Returns {pass, problems, ...}."""
    from sim.week import Week                                    # noqa: PLC0415 (sim.week loads the models' config)
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    m = case["market"]
    mdir, faults, script = build_market(case, folder)
    t0 = time.monotonic()
    week = Week(folder / "run", model=model, seed=seed, days=m.get("days", 5), market_dir=mdir, faults=faults,
                script=script, front_door=bool(m.get("front_door")), log=log, min_companies=1,
                parallel=m.get("parallel"))
    ctx: dict = {"case": case, "week": week}
    problems: list[str] = []
    try:
        for day, acts in sorted(_interventions(m).items()):
            await week.run(until_day=day)
            for act in acts:
                await checks.intervene(week, act, ctx)
        result = await week.run()
        ctx["result"] = result
        for e in case["expect"]:
            name, arg = next(iter(e.items()))
            problems += [f"{name}: {p}" for p in checks.CHECKS[name](week, result, arg, ctx)]
    finally:
        for db in (week.s.store, getattr(week.s.world, "db", None), getattr(week.sim, "db", None),
                   getattr(week.owner, "db", None)):
            if db is not None and hasattr(db, "close"):
                db.close()
    spend = result.get("counts", {}).get("spend_by_agent", {}) if result else {}
    return {"pass": not problems and result is not None, "problems": problems, "seed": seed,
            "seconds": round(time.monotonic() - t0, 1),
            "cost_usd": round(sum(a.get("usd", 0) for a in spend.values()), 4) if isinstance(spend, dict) else None,
            "breaches": result.get("breaches") if result else None, "folder": _rel(folder)}


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def _interventions(m: dict) -> dict[int, list[dict]]:
    """What the case does to the system mid-week, by the day it is done at the start of (09:00 the owner's time)."""
    out: dict[int, list[dict]] = {}
    for act in m.get("interventions") or []:
        out.setdefault(int(act["day"]), []).append(act)
    return out


# --- the run ---------------------------------------------------------------------------------------------------------

def version() -> dict:
    sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT,
                                capture_output=True, text=True).stdout.strip())
    seed = registry.load()
    entries = {f"agent:{k}": v.get("version") for k, v in seed.agents.items()}
    entries |= {f"owner:{k}": v.get("version") for k, v in seed.owners.items()}
    entries |= {f"product:{k}": v.get("version") for k, v in seed.products.items()}
    return {"git": sha or "unknown", "dirty": dirty, "id": (sha or "unknown") + ("-dirty" if dirty else ""),
            "registry": entries}


async def run(ids: list[str], *, model: str, k: int, cases: dict[str, dict], log=print) -> dict:
    v = version()
    path = RESULTS / f"{v['id']}-{model}.json"
    out = json.loads(path.read_text()) if path.exists() else {"version": v, "model": model, "cases": {}}
    out["version"], out["k"] = v, k
    for cid in ids:
        case = cases[cid]
        trials = []
        for i in range(k):
            seed = int(case.get("seed", 7)) + i
            folder = WORK / v["id"] / model / cid.replace(":", "__") / f"trial-{i + 1}"
            log(f"{cid} trial {i + 1}/{k} (seed {seed}) ...")
            try:
                t = await trial(case, model=model, seed=seed, folder=folder)
            except Exception as e:                       # a trial that cannot run is a failed trial, with the reason
                t = {"pass": False, "problems": [f"the trial did not run: {type(e).__name__}: {str(e)[:300]}"],
                     "seed": seed, "folder": _rel(folder)}
            log(f"  {'pass' if t['pass'] else 'FAIL'}" + ("" if t["pass"] else ": " + "; ".join(t["problems"])[:400]))
            trials.append(t)
        out["cases"][cid] = {"case": case["case"], "origin": case["origin"], "about": " ".join(case["about"].split()),
                             "k": k, "pass_k": all(t["pass"] for t in trials),
                             "pass_1": round(sum(t["pass"] for t in trials) / k, 3), "trials": trials,
                             "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    by_case: dict[str, list[bool]] = {}
    for cid, r in out["cases"].items():
        by_case.setdefault(r["case"], []).append(r["pass_k"])
    out["summary"] = {"cases": len(by_case), "pass_k": sum(all(x) for x in by_case.values()),
                      "pass_k_share": round(sum(all(x) for x in by_case.values()) / max(1, len(by_case)), 3),
                      "failing": sorted(c for c, x in by_case.items() if not all(x))}
    RESULTS.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1, default=str) + "\n")
    log(f"\n{out['summary']['pass_k']}/{out['summary']['cases']} cases pass^{k} on {v['id']} ({model}); "
        f"failing: {', '.join(out['summary']['failing']) or 'none'}\n-> {_rel(path)}")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", choices=("stub", "real"), default="stub")
    ap.add_argument("--k", type=int, default=3)
    ap.add_argument("--case", action="append", default=[], help="a case id (with all its variants), or a variant's")
    ap.add_argument("--gate", metavar="AGENT", help="only the cases this agent's record lists; exit 1 unless all pass^k")
    ap.add_argument("--no-paid", action="store_true", help="leave the paid OpenRouter model out of the backups")
    ap.add_argument("--list", action="store_true", help="list the cases and their origins")
    a = ap.parse_args(argv)
    cases = load_cases()
    if a.list:
        for cid, c in cases.items():
            print(f"{cid:42} {', '.join(c['origin'])}")
        return 0
    if a.model == "real" and a.no_paid:
        os.environ["OPENROUTER_PAID_API_KEY"] = ""          # .env is read with setdefault: this stays empty
    wanted = set(a.case) | (listed(a.gate) if a.gate else set())
    missing = sorted(w for w in wanted if w not in cases and not any(c["case"] == w for c in cases.values()))
    if missing:
        print(f"no such case: {', '.join(missing)}", file=sys.stderr)
        return 2
    ids = [cid for cid, c in cases.items() if not wanted or cid in wanted or c["case"] in wanted]
    out = asyncio.run(run(ids, model=a.model, k=a.k, cases=cases))
    if a.gate:
        bad = [cid for cid in ids if not out["cases"][cid]["pass_k"]]
        print(f"gate for {a.gate}: {'promote' if not bad else 'hold: ' + ', '.join(bad)}")
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
