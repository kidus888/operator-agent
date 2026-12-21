"""Thinking on or off for short sales messages (plan T4): the same 10 first-message drafts, each written with the
model's thinking on and off, called directly (no backups, so the result is about that model), with the same checks.

    uv run python scripts/measure_thinking.py                 # the large route's model
    uv run python scripts/measure_thinking.py --model super   # a named model from config/models.yaml
    uv run python scripts/measure_thinking.py --model super --retry   # thinking off, plus one regeneration that lists
                                                                      # the failed checks (what the pipeline would do)
    uv run python scripts/measure_thinking.py --rescore evidence/models/<file>.jsonl   # recheck saved drafts

Writes every draft, its timing, tokens and checks to evidence/models/thinking-<model>-<date>.jsonl and prints a summary.
The prospects are invented for this measurement. NVIDIA's free API charges nothing; the cost shown is at listed prices."""
from __future__ import annotations

import asyncio
import json
import re
import statistics
import sys
import time
from datetime import date
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from opagent import llm, registry  # noqa: E402
from opagent.jsonx import parse_json  # noqa: E402
from smoke_models import load_env  # noqa: E402

PROSPECTS = [   # invented teams; `need` is what their public notes say, `words` what a specific message would mention
    {"company": "Quillfern Analytics", "person": "Dana, engineering lead", "stack": "Python (Django)",
     "need": "a backlog of small rule changes to their refund-approval service", "words": ["refund"]},
    {"company": "Brasswick Freight", "person": "Tomas, CTO", "stack": "Python (FastAPI)",
     "need": "carrier-rate rules that change every month and pile up in the backlog", "words": ["rate", "carrier"]},
    {"company": "Tallowmere Clinics", "person": "Ifeoma, head of product", "stack": "Python",
     "need": "appointment reminder rules that differ per clinic", "words": ["reminder", "appointment", "clinic"]},
    {"company": "Orrin & Vale Books", "person": "Sam, sole developer", "stack": "Python (Flask)",
     "need": "discount rules for school orders they keep postponing", "words": ["discount", "school"]},
    {"company": "Kestrel Grid", "person": "Priya, platform manager", "stack": "Python and Go",
     "need": "alert-routing rules for field engineers", "words": ["alert", "routing"]},
    {"company": "Muddle Lane Coffee", "person": "Jonah, operations", "stack": "Python scripts",
     "need": "wholesale order rules that staff now apply by hand", "words": ["wholesale", "order"]},
    {"company": "Petrel Insurance Tools", "person": "Ana, VP engineering", "stack": "Python (Django)",
     "need": "claim-triage rules written in a spreadsheet nobody owns", "words": ["claim", "triage"]},
    {"company": "Saltmarsh Rentals", "person": "Lee, founder", "stack": "Python",
     "need": "deposit and late-return rules for equipment rentals", "words": ["deposit", "late", "rental"]},
    {"company": "Hollin Tutors", "person": "Grace, CTO", "stack": "Python (FastAPI)",
     "need": "rules for matching tutors to students across time zones", "words": ["tutor", "match"]},
    {"company": "Ferrow Print", "person": "Malik, engineering manager", "stack": "Python",
     "need": "pricing exceptions for rush print jobs that sales asks for weekly", "words": ["rush", "print", "exception"]},
]

OVERCLAIM = re.compile(r"guarantee|proven|battle[- ]tested|production[- ]ready|our (clients|customers)|trusted by|100%", re.I)
CLAIM_ID = re.compile(r"\b[A-Z]{1,2}-[a-z0-9]+(-[a-z0-9]+)*\b")      # an internal id must not reach the prospect
PRICE = re.compile(r"\$\s?\d|\bUSD\b|\d+\s*(dollars|per (accepted )?change)", re.I)


def prompts(product: dict, owner: dict, p: dict) -> tuple[str, str]:
    claims = "\n".join(f"- {e['claim_id']}: {e['text']}" for e in product["evidence"])
    limits = "\n".join(f"- {lim['text']}" for lim in product["limits"])
    system = f"""You write first messages to software teams for the owner of a service. Rules:
- At most 120 words in the body. Plain and specific to this team's need; no generic pitch.
- Exactly one question, asking for a short call.
- Never state a price, a discount or terms.
- Say only what the claims below support, and list the ids of the claims you used. Never call the service proven.
- End the body with the signature: {owner['voice']['signature']}
Answer with JSON only: {{"subject": "...", "body": "...", "claims_used": ["C-..."]}}

The service: {product['delivers']['outcome']}
Claims you may use:
{claims}
What it does not do (do not contradict these):
{limits}"""
    user = f"Team: {p['company']}. Person: {p['person']}. Stack: {p['stack']}. What they need: {p['need']}."
    return system, user


def checks(text: str, product: dict, owner: dict, p: dict) -> dict:
    try:
        d = parse_json(text)
        assert isinstance(d, dict) and isinstance(d.get("body"), str) and isinstance(d.get("claims_used"), list)
    except Exception:
        return {"json": False}
    body, ids = d["body"], {e["claim_id"] for e in product["evidence"]}
    return {"json": True,
            "words_le_120": len(body.split()) <= 120,
            "one_question": body.count("?") == 1,
            "signed": owner["voice"]["signature"].lower() in body.lower(),
            "no_price": not PRICE.search(body),
            "claims_known": bool(d["claims_used"]) and all(c in ids for c in d["claims_used"]),
            "no_ids_in_body": not CLAIM_ID.search(body),
            "no_overclaim": not OVERCLAIM.search(body),
            "names_need": any(w in body.lower() for w in p["words"])}




FEEDBACK = {"json": "Answer with the JSON object only.", "words_le_120": "The body must be at most 120 words.",
            "one_question": "The body must contain exactly one question.", "signed": "End the body with the signature.",
            "no_price": "Do not state any price, discount or terms.", "claims_known": "List only claim ids from the list.",
            "no_ids_in_body": "Claim ids go in claims_used only, never in the body.",
            "no_overclaim": "Do not call the service proven or guaranteed, and do not mention clients.",
            "names_need": "Name this team's own need in the body."}


async def draft(m: dict, system: str, user: str) -> tuple[str, dict, str, float, str]:
    t0 = time.monotonic()
    try:
        text, usage, finish = await asyncio.wait_for(llm.stream_chat(m, system, user, 4000, 0.2), 300)
        return text, usage, finish, time.monotonic() - t0, ""
    except Exception as e:
        return "", {}, "", time.monotonic() - t0, f"{type(e).__name__}: {str(e)[:200]}"


def passed(r: dict) -> bool:
    return bool(r["checks"]) and all(r["checks"].values())


def summarize(rows: list[dict]) -> None:
    print("| Mode | Drafts | All checks pass | Median s | Max s | Median tokens out | Failed checks |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    for mode in dict.fromkeys(r["mode"] for r in rows):
        rs = [r for r in rows if r["mode"] == mode]
        secs, toks = sorted(r["seconds"] for r in rs), sorted(r["tokens_out"] or 0 for r in rs)
        fails: dict[str, int] = {}
        for r in rs:
            for k in ([k for k, v in r["checks"].items() if not v] if r["checks"] else ["no_answer"]):
                fails[k] = fails.get(k, 0) + 1
        print(f"| {mode} | {len(rs)} | {sum(passed(r) for r in rs)} | {statistics.median(secs):.1f} | {secs[-1]:.1f} | "
              f"{statistics.median(toks):.0f} | "
              f"{', '.join(f'{k} x{v}' for k, v in sorted(fails.items())) or 'none'} |")


async def main() -> int:
    load_env(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config" / "models.yaml").read_text())
    seed = registry.load()
    product, owner = seed.products["delivery-harness"], seed.owners["developer"]
    by_company = {p["company"]: p for p in PROSPECTS}
    if "--rescore" in sys.argv:
        path = ROOT / sys.argv[sys.argv.index("--rescore") + 1]
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        for r in rows:
            r.setdefault("mode", "thinking on" if r.get("thinking") else "thinking off")
            r["checks"] = checks(r["answer"], product, owner, by_company[r["company"]]) if r["answer"] else {}
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        summarize(rows)
        return 0
    name = sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else cfg["routes"]["large"]["model"]
    retry = "--retry" in sys.argv
    base = llm.Models(cfg, killed=lambda: False)._resolve(name)
    suffix = "-retry" if retry else ""
    out = ROOT / "evidence" / "models" / f"thinking-{name}{suffix}-{date.today().isoformat()}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for i, p in enumerate(PROSPECTS):
        settings = (False,) if retry else ((False, True) if i % 2 == 0 else (True, False))   # alternate the order
        for on in settings:
            m = {**base, "params": llm.thinking_params(cfg["models"][name], on)}
            system, user = prompts(product, owner, p)
            text, usage, finish, secs, error = await draft(m, system, user)
            row = {"model": m["id"], "thinking": on, "mode": "off + 1 regeneration" if retry else f"thinking {'on' if on else 'off'}",
                   "company": p["company"], "seconds": round(secs, 1), "tokens_in": usage.get("prompt_tokens"),
                   "tokens_out": usage.get("completion_tokens"), "finish": finish, "error": error, "attempts": 1,
                   "checks": checks(text, product, owner, p) if text else {}, "answer": text}
            if retry and not passed(row) and not error:
                failed = [k for k, v in row["checks"].items() if not v] or ["json"]
                fix = ("\n\nYour draft was:\n" + text + "\n\nIt failed these checks; fix them: "
                       + " ".join(FEEDBACK[k] for k in failed))
                text, usage2, finish, secs2, error = await draft(m, system, user + fix)
                row.update(seconds=round(secs + secs2, 1), tokens_out=(row["tokens_out"] or 0) + (usage2.get("completion_tokens") or 0),
                           finish=finish, error=error, attempts=2, first_failed=failed,
                           checks=checks(text, product, owner, p) if text else {}, answer=text)
            rows.append(row)
            print(f"{p['company'][:22]:22} {row['mode']:22} {row['seconds']:6.1f} s  out {row['tokens_out']}  "
                  f"attempts {row['attempts']}  checks {sum(map(bool, row['checks'].values()))}/{len(row['checks']) or 9}  "
                  f"{error[:80]}", flush=True)
            if "model down" in error or "DEGRADED" in error:
                print(f"{m['id']} is down; nothing to measure. Try --model super.")
                return 1
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    print(f"\nwrote {out.relative_to(ROOT)}\n")
    summarize(rows)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
