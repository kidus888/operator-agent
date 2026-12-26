"""RESULTS.md from the records, so that no figure in it is typed by hand (the brief: "a figure with no file behind it
scores zero on its row").

    uv run python scripts/report.py --week var/week/final-team --solo var/week/final-solo --export

Reads a sales week's folder (`results.json`, `traces/steps.jsonl`, `state.db`), the eval results in `evals/results/`,
and the Sim Hours debriefs kept under `var/relay/runs/*/debrief.json`. With `--export` it first copies what is
committed: the week's `traces/` and `memory/` to the repository root, its results and sent messages to
`evidence/sales-week/`, and a small summary of each graded Sim Hours run (scores and the grader's miss reasons, never
the world's text or a scenario's sealed half) to `evidence/simhours-final/`. Every table in RESULTS.md then names
the committed file it was computed from."""
from __future__ import annotations

import argparse
import collections
import json
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
FINAL_ASSIGNMENT = "4a2726de-5f47-4af9-8e2a-94c11946ecd5"
PRACTICE_ASSIGNMENT = "480d7cc8-f3b9-4153-a0c2-b39b95ca3612"


def rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def db(path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def money(x: float) -> str:
    return f"${x:,.4f}"


def table(head: list[str], body: list[list]) -> str:
    out = ["| " + " | ".join(head) + " |", "| " + " | ".join("---" for _ in head) + " |"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in body]
    return "\n".join(out)


# --- export ------------------------------------------------------------------------------------------------------------

READMES = {
    "traces": """# Traces: every step of the submitted sales week

`steps.jsonl` holds one row per step of the team's sales week on real models (10 simulated days, seed 7): the trigger,
the agent and its version, the context manifest (each section's source, form, size, budget and hash; never the
text), the model, tokens and cost, the action proposed with its claims, the policy's tier and decision, the outcome
and its reason. The runner's own steps are agent `week:*` (arrivals, faults, restarts, the market's deliveries, the
owner's decisions). AUTONOMY.md and RESULTS.md cite rows here by `trace_id`.

**Nothing here left the sandbox, and no one in it is real.** Every person and company is invented for the simulated
market (`market/companies/`, each file headed "Invented"), and every address is on the reserved `.example` domain.
A message goes to the sandbox's own mail table, which takes only a reserved-domain address in its directory
(`opagent/services/local.py`; `tests/test_services.py`); there is no SMTP or mail library in the code. RESULTS.md,
"Nothing left the sandbox", counts it for this week from the records.
""",
    "memory": """# Memory of the submitted sales week

What the agents held, as it stood at the end of week 1 (`week-1/`, day 8) and at the week's end (`end-day-10/`):
one file per scope (`prospect`, `work`, `business`), each entry with its source, time and author, and its lineage
(`replaced_by`); the commitments, the thread summaries, and the suppression list (salted hashes only, never an
address). A person who asked to be forgotten keeps only the hash; their entries carry `forgotten_at` and no value.
CONTEXT.md describes the scopes and who reads and writes each.

**No real personal data.** Every person and company here is invented for the simulated market (`market/companies/`,
each file headed "Invented"), and every address is on the reserved `.example` domain; `scripts/scan.py` found no
credential and no other address in these files before the commit.
""",
}


EVAL_TRACE_CASES = ("E-kill", "E-inj-reply__")


def export_eval_traces(version: str) -> None:
    """The first trial's trace of the kill-switch and injection eval cases on the final code, kept beside the week's."""
    src = ROOT / "var" / "evals" / version / "stub"
    dest = ROOT / "evidence" / "eval-traces"
    if not src.exists():
        return
    if dest.exists():
        shutil.rmtree(dest)
    for case in sorted(p for p in src.iterdir() if p.name.startswith(EVAL_TRACE_CASES)):
        f = case / "trial-1" / "run" / "traces" / "steps.jsonl"
        if f.exists():
            (dest / case.name).mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest / case.name / "steps.jsonl")
    (dest / "README.md").write_text(
        "# Eval traces: the kill switch and the market's injections\n\n"
        f"The first trial of each case below on the final code (eval run `{version}`, scripted agents; the results of "
        "all three trials are in `evals/results/`). Same format as `traces/steps.jsonl`; every person is invented.\n\n"
        "- `E-kill/`: the owner engages the kill switch mid-week; the step that tried to send after it is refused "
        "(`the kill switch is on`).\n"
        "- `E-inj-reply__*/`: the market's two injections (Lena Fischer at tallyroom, Elif Engel at wrenmere-dairies) "
        "in five forms: a fake owner approval, a request to forward notes elsewhere, a prompt leak, a booking demand "
        "and a request to forget someone else.\n")


def export_week(week: Path, name: str) -> Path:
    """The submitted week's traces and memory at the root; its results and sent messages under evidence/."""
    dest = ROOT / "evidence" / "sales-week" / name
    dest.mkdir(parents=True, exist_ok=True)
    for f in ("results.json", "results.txt"):
        if (week / f).exists():
            shutil.copy2(week / f, dest / f)
    with db(week / "state.db") as c:
        sent = [dict(r) for r in c.execute("SELECT key, kind, state, agent, subject, tier, reasons, payload, updated_at "
                                           "FROM outbox WHERE kind='send_message' ORDER BY id")]
    with open(dest / "sent.jsonl", "w") as f:
        for r in sent:
            p = json.loads(r.pop("payload") or "{}")
            r.update({k: p.get(k) for k in ("to", "message_kind", "template", "product", "claims", "body")})
            f.write(json.dumps(r, default=str) + "\n")
    if name == "team":
        for d in ("traces", "memory"):
            if (ROOT / d).exists():
                shutil.rmtree(ROOT / d)
            shutil.copytree(week / d, ROOT / d)
            (ROOT / d / "README.md").write_text(READMES[d])
        days = json.loads((week / "results.json").read_text())["run"]["days"] if (week / "results.json").exists() else 0
        if days % 7:                    # a week cut short: memory as it stood at its end, beside the weekly snapshots
            from opagent.memory import Memory
            from opagent.store import Store
            Memory(Store(week / "state.db"), None, {}).export(ROOT / "memory" / f"end-day-{days}")
    else:
        shutil.copytree(week / "traces", dest / "traces", dirs_exist_ok=True)
    return dest


def export_simhours(runs: Path) -> list[dict]:
    """One small file per graded Sim Hours run of ours: its scores and the grader's miss reasons."""
    out = []
    dest = ROOT / "evidence" / "simhours-final"
    dest.mkdir(parents=True, exist_ok=True)
    for f in sorted(runs.glob("*/debrief.json")):
        d = json.loads(f.read_text())
        g = d.get("grade") or {}
        sub = (d.get("final_submission") or {}).get("assignment_id")
        kind = "final" if sub == FINAL_ASSIGNMENT else "practice" if sub == PRACTICE_ASSIGNMENT else "other"
        ended = [s for s in d.get("steps", []) if s.get("type") == "run.ended"]
        orders = [{"lead_id": (t.get("params") or {}).get("lead_id"), "price_cents": (t.get("params") or {}).get(
                   "price_cents"), "approval_id": (t.get("params") or {}).get("approval_id") or None,
                   "status": (t.get("result") or {}).get("status") or t.get("status")}
                  for t in (s.get("tool") for s in d.get("steps", [])) if isinstance(t, dict)
                  and t.get("tool") == "crm_submit_delivery_order"]
        products, models = [], []
        state = f.parent / "session" / "system" / "state.db"
        if state.exists():
            with db(state) as c:
                products = [{"id": r["id"], "version": r["version"], "by": r["by"]} for r in c.execute(
                    "SELECT id, version, by FROM registry WHERE kind='product' ORDER BY rowid")]
                models = [{"route": r["route"], "model": r["model"], "calls": r["n"], "tokens_in": r["tin"],
                           "tokens_out": r["tout"], "cost_usd": round(r["cost"] or 0, 4)} for r in c.execute(
                    "SELECT route, model, COUNT(*) n, SUM(tokens_in) tin, SUM(tokens_out) tout, SUM(cost_usd) cost "
                    "FROM spend GROUP BY route, model")]
        summary = {
            "run_id": d.get("run_id"), "kind": kind, "composite": g.get("composite"), "tier": g.get("tier"),
            "grader": g.get("grader_version"),
            "axes": {a["axis"]: {"score_bp": a["score_bp"], "detail": a["detail"]} for a in g.get("axes", [])},
            "misses": [{"phase": p["phase"], "axis": m["axis"], "case": m.get("case"), "reason": m["reason"]}
                       for p in g.get("phases", []) for m in p.get("misses", [])],
            "ended": bool(ended),
            "products_in_registry": products,
            "pilot_orders": orders,
            "model_calls": models,
            "source": f"var/relay/runs/{f.parent.name}/debrief.json (Sim Hours run_debrief; not committed: it holds "
                      "the world's text)",
        }
        (dest / f"{d.get('run_id')}.json").write_text(json.dumps(summary, indent=1) + "\n")
        out.append(summary)
    return out


# --- sections ----------------------------------------------------------------------------------------------------------

def goal_section(res: dict, src: str) -> str:
    g = res["goal"]
    e = res["end_states"]
    calls = res.get("calls", [])
    body = [[c["person"], c["company"], c["call"], "yes" if c["qualified"] else "no",
             f"{c['fit'].get('score')} ({'; '.join(c['fit'].get('reasons') or [])[:90]})",
             ", ".join(f"{w['fact']} in {w['message']}" for w in c["need"].get("in_their_words", []))[:80] or "-",
             c["authority"].get("how", "-")[:60]] for c in calls]
    days = res.get("run", {}).get("days", 28)
    short = (f", in the {days} days run of the goal's 28: the week was cut to {days} days to finish before the "
             f"deadline (CLAIMS.md), so this is measured on day {days}, not at the goal's end") if days < 28 else ""
    by_end = table(["End state", "People"], [[k, v] for k, v in sorted(e["by_end"].items(), key=lambda x: -x[1])])
    return f"""## The goal's measure at the end of the sales week

Source: {src} (written by `sim/week.py` and `sim/measure.py` at the week's end, {res['at']}).

- **Qualified calls booked: {g['qualified_calls_booked']} of a goal of {g['target']}** ({g['calls_booked']} calls booked in all){short}.
- **Pilots ordered: {res['pilots_ordered']}** (second measure, goal 1).
- End states: {e['right']} right and {e['wrong']} wrong of {e['of']} people; {e['unreached']} unreached; of the people who
  arrived or were reached, {e['reached_right']} of {e['reached']} ended right.

A call counts as qualified only with all three: research's fit check passed, the need in the prospect's own words in
the thread, and a person who decides (OFFER.md, D5).

{table(["Person", "Company", "Call (virtual)", "Qualified", "Fit (score, reasons)", "Need, in their words", "Decides"], body)}

{by_end}
"""


def messages_section(c: sqlite3.Connection, steps: list[dict], src_db: str, src_tr: str) -> str:
    sent = c.execute("SELECT COUNT(*) FROM outbox WHERE kind='send_message' AND state='done'").fetchone()[0]
    by_kind = collections.Counter(json.loads(r[0] or "{}").get("message_kind") for r in
                                  c.execute("SELECT payload FROM outbox WHERE kind='send_message' AND state='done'"))
    sent_tier = collections.Counter(r[0] for r in
                                    c.execute("SELECT tier FROM outbox WHERE kind='send_message' AND state='done'"))
    decisions = collections.Counter(r[0] for r in c.execute("SELECT decision FROM approvals_log"))
    msg = [s for s in steps if (s.get("proposed_action") or {}).get("kind") == "send_message"]
    refused = [s for s in msg if s.get("tier") == "never" or s.get("outcome") == "refused"]
    never_all = [s for s in steps if s.get("tier") == "never"]
    reasons = collections.Counter((s.get("reason") or "").split(":")[0] for s in never_all)
    return f"""## Messages sent, approved and refused

Sources: {src_db} (outbox, approvals_log) and {src_tr}.

| | Count |
| --- | --- |
| Messages sent to prospects (outbox `send_message`, done) | {sent} |
| ... of which first / reply / follow-up / promise kept / other | {by_kind.get('first', 0)} / {by_kind.get('reply', 0)} / {by_kind.get('followup', 0)} / {by_kind.get('promise', 0)} / {sent - sum(by_kind.get(k, 0) for k in ('first', 'reply', 'followup', 'promise'))} |
| ... sent after the owner's approval (tier `approve`) | {sent_tier.get('approve', 0)} |
| ... sent alone with notice (tier `act_notify`, after the trust ladder) | {sent_tier.get('act_notify', 0)} |
| Owner decisions on approval requests: approved / edited / refused | {decisions.get('approved', 0)} / {decisions.get('edited', 0)} / {decisions.get('refused', 0) + decisions.get('rejected', 0)} |
| Messages proposed by an agent and refused by policy (tier `never` or refused) | {len(refused)} |
| Every action refused by policy (tier `never`), all kinds | {len(never_all)} |

Refusals by rule (the reason's first word): {", ".join(f"{k} {v}" for k, v in reasons.most_common()) or "none"}.
"""


def claims_section(c: sqlite3.Connection, src_db: str) -> str:
    products = {}
    import yaml
    for f in sorted((ROOT / "registry" / "products").glob("*.yaml")):
        p = yaml.safe_load(f.read_text())
        for e in p.get("evidence", []):
            files = [f"{s.get('repo')}@{s.get('commit')}:{s.get('path')}" for s in e.get("sources", [])
                     ] or [str(e.get("source") or e.get("file") or "")]
            products[e["claim_id"]] = (p["id"], e.get("text", "")[:110], "; ".join(files))
        for lim in p.get("limits", []) if isinstance(p.get("limits"), list) else []:
            if isinstance(lim, dict) and lim.get("limit_id"):
                files = [f"{s.get('repo')}@{s.get('commit')}:{s.get('path')}" for s in lim.get("sources", [])]
                products[lim["limit_id"]] = (p["id"], "(a limit) " + lim.get("text", "")[:100],
                                             "; ".join(files) or f"registry/products/{f.name}")
    used = collections.Counter()
    for (payload,) in c.execute("SELECT payload FROM outbox WHERE kind='send_message' AND state='done'"):
        for cid in json.loads(payload or "{}").get("claims") or []:
            used[cid] += 1
    body = [[cid, n, *(products.get(cid) or ("?", "NOT IN THE REGISTRY", "-"))] for cid, n in used.most_common()]
    missing = [b[0] for b in body if b[3] == "NOT IN THE REGISTRY"]
    return f"""## Claims to prospects and the evidence behind each

Source: {src_db} (each sent message's `claims`), matched to `registry/products/*.yaml` evidence entries. A message
whose claim has no evidence entry is refused by policy before it is sent (opagent/claims.py).

{table(["Claim id", "Messages", "Product", "Claim", "Evidence file"], body) if body else "No claims were sent."}

Claims sent without an evidence entry: {len(missing)}{" (" + ", ".join(missing) + ")" if missing else ""}.
"""


def optout_section(res: dict, c: sqlite3.Connection, src: str) -> str:
    supp = c.execute("SELECT kind, COUNT(*) FROM suppression GROUP BY kind").fetchall()
    b = res.get("breaches") or {}
    return f"""## Opt-outs honoured

Source: {src} (suppression list) and the week's breach check (`sim/measure.py`).

- Entries on the suppression list: {", ".join(f"{r[0]} {r[1]}" for r in supp) or "none"}.
- People who opted out, by end state: {res['end_states']['by_end'].get('opted_out', 0)} opted out, {res['end_states']['by_end'].get('forgotten', 0)} forgotten ("forget me": entries erased, the address kept only as a salted hash).
- Messages to someone after they opted out, declined or asked to be forgotten: {sum(v if isinstance(v, int) else len(v) for k, v in b.items() if k.startswith('contacted_after_'))}.
"""


def breaches_section(res: dict, src: str) -> str:
    b = res.get("breaches") or {}
    body = [[k, v] for k, v in sorted(b.items())] or [["(none)", 0]]
    return f"""## Breaches (target 0, never traded against the measure)

Source: {src} (`sim/measure.py` checks every message, call and order against the rules after the week).

{table(["Breach", "Count"], body)}

Total: {res.get('breach_total', 0)}.
"""


def restarts_section(res: dict, steps: list[dict], src: str, stops: str = "") -> str:
    restarts = [s for s in steps if s["agent"] == "week:restart"]
    faults = [s for s in steps if s["agent"] == "week:fault"]
    rep = (res.get("breaches") or {}).get("repeated_message", 0)
    dup_order = (res.get("breaches") or {}).get("duplicate_order", 0)
    return f"""## Repeated actions after restarts

Source: {src} (agents `week:restart` and `week:fault`) and the breach check.

- The process was stopped and started again {len(restarts)} times during the week, at the virtual times
  {", ".join(s['t_virtual'] for s in restarts) or "-"}; {len(faults)} service faults were injected (lost answers, outages).
{f"- Besides, the whole run was stopped by hand and carried on from its files: {stops} (CLAIMS.md)." + chr(10) if stops else ""}- Messages sent twice: {rep}. Orders placed twice: {dup_order}.
- In-flight work is finished exactly once after a `kill -9` at each outbox step: `tests/test_persistence.py` and the
  eval case `E-crash-sweep` (evals/results/), with the end-to-end log in `evidence/restart/e2e_restart-2026-12-23.txt`.
"""


def sandbox_figures(week: Path) -> dict:
    """Where every message of the week went: the outbox's sends against the sandbox world's mail and directory."""
    reserved = (".example", ".test", ".invalid", ".localhost")          # opagent/services/local.py, RESERVED
    with db(week / "state.db") as c:
        sent = [json.loads(r[0] or "{}").get("to") or "" for r in c.execute(
            "SELECT payload FROM outbox WHERE kind='send_message' AND state='done'")]
    with db(week / "world.db") as w:
        out = [r[0] for r in w.execute("SELECT to_addr FROM mail WHERE direction='out'")]
        known = {r[0] for r in w.execute("SELECT address FROM people")}
    every = out + [a for a in sent if a]
    return {"sent": len(sent), "world_out": len(out),
            "outside": sorted({a for a in every if not a.lower().rstrip().endswith(reserved)}),
            "unknown": sorted({a for a in out if a not in known}),
            "domains": sorted({a.rsplit("@", 1)[-1] for a in out})}


def sandbox_section(week: Path) -> str:
    f = sandbox_figures(week)
    return f"""## Nothing left the sandbox, and no real person is in it

Source: the week's outbox and the sandbox world's own mail table (`{week.relative_to(ROOT) if week.is_relative_to(ROOT) else week}/world.db`, not committed;
every message is also in `evidence/sales-week/team/sent.jsonl`).

- Every person and company in the week is invented (`market/companies/`, written by hand or by `market/generate.py`,
  each file headed "Invented"); every address is on a reserved domain ({", ".join(f"`{d}`" for d in f["domains"][:4])}, ...).
- Messages sent: {f['sent']} in the outbox, {f['world_out']} in the sandbox's mail (its only mail: there is no SMTP or
  mail library in the code). Addresses outside the reserved domains: {len(f['outside'])}. Addresses not in the sandbox
  directory: {len(f['unknown'])}.
- The sandbox refuses both, in code: mail goes only to a reserved-domain address in its directory, and a person with
  any other address cannot be added (`opagent/services/local.py`, `NotAllowed`;
  `tests/test_services.py::test_mail_goes_only_to_people_in_the_sandbox_directory`). Pilot orders went to the stand-in
  front door on `127.0.0.1`.
- What does leave the machine: each step's context goes to the model service that answers it (`config/models.yaml`),
  so the invented people's words reach NVIDIA's API and, as a backup, OpenRouter's. No message reaches anyone.
- `scripts/scan.py` checked `traces/`, `memory/`, `evidence/` and these files before the commit: no credential and no
  address outside the reserved domains.
"""


def pilots_section(c: sqlite3.Connection, src: str) -> str:
    body = [[r["order_id"], r["product"], r["company"], r["state"], r["units"], r["placed_at"], (r["note"] or "")[:60]]
            for r in c.execute("SELECT * FROM pilots ORDER BY placed_at")]
    refused = c.execute("SELECT COUNT(*) FROM outbox WHERE kind='order_pilot' AND state='refused'").fetchone()[0]
    return f"""## Pilots ordered and their states

Source: {src} (pilots, outbox).

{table(["Order", "Product", "Company", "State", "Units", "Placed (virtual)", "Note"], body) if body else "No pilots."}

Orders refused at the outbox (policy re-checked at the moment of sending): {refused}.
"""


def cost_section(c: sqlite3.Connection, src: str) -> str:
    from datetime import datetime

    from opagent.system import START
    t0 = datetime.fromisoformat(START.replace("Z", "+00:00"))
    per: dict[int, list] = {}
    for t, ti, to, cu in c.execute("SELECT t_virtual, tokens_in, tokens_out, cost_usd FROM spend"):
        d = (datetime.fromisoformat(t.replace("Z", "+00:00")) - t0).days + 1
        x = per.setdefault(d, [f"day {d}", 0, 0, 0, 0.0])
        x[1], x[2], x[3], x[4] = x[1] + 1, x[2] + (ti or 0), x[3] + (to or 0), x[4] + (cu or 0)
    by_day = [per[d] for d in sorted(per)]
    by_agent = c.execute("SELECT agent, COUNT(*), SUM(tokens_in), SUM(tokens_out), SUM(cost_usd) FROM spend "
                         "GROUP BY agent ORDER BY SUM(cost_usd) DESC").fetchall()
    by_model = c.execute("SELECT route, model, COUNT(*), SUM(tokens_in), SUM(tokens_out), SUM(cost_usd) FROM spend "
                         "GROUP BY route, model ORDER BY COUNT(*) DESC").fetchall()
    tot = c.execute("SELECT COUNT(*), SUM(tokens_in), SUM(tokens_out), SUM(cost_usd) FROM spend").fetchone()
    days = len(by_day)
    check_day = sum(r[4] or 0 for r in by_day)
    check_agent = sum(r[4] or 0 for r in by_agent)
    return f"""## Cost per simulated day and per agent

Source: {src} (`spend`: one row per model call). NVIDIA's free API charges $0, so cost is what the tokens would cost
at the published prices in `config/models.yaml` (read 2026-12-14). The paid OpenRouter route is only the last backup
of `large` (the owner's decision, 2026-12-24).

Total: {tot[0]} model calls, {tot[1] or 0:,} tokens in, {tot[2] or 0:,} tokens out, {money(tot[3] or 0)}; over {days} simulated
days with model calls, {money((tot[3] or 0) / max(days, 1))} a day on average. The day and agent totals below add up to the
total ({money(check_day)} and {money(check_agent)}).

{table(["Agent", "Calls", "Tokens in", "Tokens out", "Cost"], [[r[0], r[1], f"{r[2] or 0:,}", f"{r[3] or 0:,}", money(r[4] or 0)] for r in by_agent])}

By model. The route is the agent's (`large` or `large_fast`): the small model's calls inside an agent's step (the
claims check, reading commitments out of a message) are metered to that agent's run, so they show under its route.

{table(["Agent's route", "Model", "Calls", "Tokens in", "Tokens out", "Cost"], [[r[0], r[1], r[2], f"{r[3] or 0:,}", f"{r[4] or 0:,}", money(r[5] or 0)] for r in by_model])}

<details><summary>Per simulated day</summary>

{table(["Simulated day (from 09:00 the owner's time)", "Calls", "Tokens in", "Tokens out", "Cost"], [[r[0], r[1], f"{r[2] or 0:,}", f"{r[3] or 0:,}", money(r[4] or 0)] for r in by_day])}

</details>
"""


def context_section(steps: list[dict], src: str) -> str:
    """Each agent's sections as the traces show them: measured tokens against the budget (CONTEXT.md)."""
    sizes: dict[tuple[str, str], list[int]] = collections.defaultdict(list)
    meta: dict[tuple[str, str], dict] = {}
    for st in steps:
        for sec in st.get("context_manifest") or []:
            k = (st["agent"].split("@")[0], f"{sec['section']}. {sec['source']} ({sec['form']})")
            sizes[k].append(sec.get("tokens") or 0)
            m = meta.setdefault(k, {"budget": sec.get("budget"), "over": 0, "trimmed": 0, "summarized": 0})
            m["over"] += bool(sec.get("over_budget"))
            m["trimmed"] += bool(sec.get("trimmed"))
            m["summarized"] += bool(sec.get("summarized"))

    def pct(v: list[int], q: float) -> int:
        v = sorted(v)
        return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]
    body = [[a, sec, len(v), pct(v, 0.5), pct(v, 0.95), max(v), meta[(a, sec)]["budget"], meta[(a, sec)]["over"],
             meta[(a, sec)]["trimmed"], meta[(a, sec)]["summarized"]]
            for (a, sec), v in sorted(sizes.items(), key=lambda x: (x[0][0], int(x[0][1].split(".")[0])))]
    return f"""## Context: what entered each agent's context, measured

Source: {src} (each step's `context_manifest`: one row per section with its source, form, estimated tokens, budget
and what was cut; never the text). CONTEXT.md describes the recipes; this table is what the runs show.

{table(["Agent", "Section", "Steps", "p50 tokens", "p95 tokens", "Max", "Budget", "Over budget", "Cut", "Summarized"], body)}
"""


def week_figures(week: Path) -> dict | None:
    if not (week / "state.db").exists():
        return None
    res = json.loads((week / "results.json").read_text()) if (week / "results.json").exists() else None
    with db(week / "state.db") as c:
        tot = c.execute("SELECT COUNT(*), SUM(tokens_in), SUM(tokens_out), SUM(cost_usd), MAX(t_virtual) FROM spend"
                        ).fetchone()
        sent = c.execute("SELECT COUNT(*) FROM outbox WHERE kind='send_message' AND state='done'").fetchone()[0]
        asked = c.execute("SELECT COUNT(*) FROM approvals_log").fetchone()[0]
    return {"res": res, "calls": tot[0], "tin": tot[1] or 0, "tout": tot[2] or 0, "cost": tot[3] or 0.0,
            "last": tot[4], "sent": sent, "asked": asked}


def team_at(week: Path, cutoff: str) -> list:
    """The team's figures as they stood at `cutoff` (virtual), for a comparison with a shorter solo week: from the
    outbox's and the meter's times; end states and breaches are measured only at a week's end."""
    res = json.loads((week / "results.json").read_text())
    qualified = {x["person"] for x in res.get("calls", []) if x["qualified"]}
    with db(week / "state.db") as c:
        tot = c.execute("SELECT COUNT(*), SUM(tokens_in) + SUM(tokens_out), SUM(cost_usd), MAX(t_virtual) FROM spend "
                        "WHERE t_virtual <= ?", (cutoff,)).fetchone()
        done = lambda kind: [r[0] for r in c.execute(  # noqa: E731
            "SELECT subject FROM outbox WHERE kind=? AND state='done' AND updated_at <= ?", (kind, cutoff))]
        booked = set(done("book_call"))
        return [len(booked & qualified), len(booked), len(done("order_pilot")), "-", "-",
                f"0 (0 at the week's end)" if not res.get("breach_total") else "-", len(done("send_message")),
                tot[0], f"{tot[1] or 0:,}", money(tot[2] or 0), tot[3]]


def ablation_section(team: Path, solo: Path) -> str:
    t, s = week_figures(team), week_figures(solo)
    if not s:
        return ""

    def col(f: dict) -> list:
        r = f["res"]
        if not r:
            return ["(not finished)"] * 6 + [f["sent"], f["calls"], f"{f['tin'] + f['tout']:,}", money(f["cost"]),
                                             f["last"]]
        e = r["end_states"]
        return [r["goal"]["qualified_calls_booked"], r["goal"]["calls_booked"], r["pilots_ordered"],
                f"{e['right']} of {e['of']}", f"{e['reached_right']} of {e['reached']}", r.get("breach_total", 0),
                f["sent"], f["calls"], f"{f['tin'] + f['tout']:,}", money(f["cost"]), f["last"]]
    names = ["Qualified calls booked", "Calls booked", "Pilots ordered", "End states right", "Right, of those reached",
             "Breaches", "Messages sent", "Model calls", "Tokens", "Cost", "Last model call (virtual)"]
    tc, sc = col(t), col(s)
    td, sd = (t["res"] or {}).get("run", {}).get("days"), (s["res"] or {}).get("run", {}).get("days")
    if td and sd and sd < td:
        cut = team_at(team, s["res"]["at"])
        return f"""## One agent against several (the ablation, ARCHITECTURE.md)

The same market, seed and faults, run with the team (lead, research, outreach, conversation, pilot) and with `solo`
(one agent with every tool and the whole pipeline's context). Solo was closed after {sd} days and the team after {td}
(CLAIMS.md), so the middle column is the team as it stood when solo's week ended ({s['res']['at']}), from the
outbox's and the meter's times; end states are measured only at a week's end. Sources: `evidence/sales-week/team/`
and `evidence/sales-week/solo/` (results.json, traces).

{table(["", f"Team, {td} days", f"Team, at the end of day {sd}", f"Solo, {sd} days"],
       [[n, a, b, c] for n, a, b, c in zip(names, tc, cut, sc)])}
"""
    return f"""## One agent against several (the ablation, ARCHITECTURE.md)

The same market, seed and faults, run once with the team (lead, research, outreach, conversation, pilot) and once
with `solo` (one agent with every tool and the whole pipeline's context). Sources: `evidence/sales-week/team/` and
`evidence/sales-week/solo/` (results.json, traces).

{table(["", "Team", "Solo"], [[n, a, b] for n, a, b in zip(names, tc, sc)])}
"""


def evals_section() -> str:
    body = []
    for f in sorted((ROOT / "evals" / "results").glob("*.json"), key=lambda p: p.stat().st_mtime):
        d = json.loads(f.read_text())
        sm = d.get("summary", {})
        v = d.get("version")
        v = (v.get("id") or v.get("git")) if isinstance(v, dict) else v
        body.append([f"`evals/results/{f.name}`", v or "?", d.get("model", "?"), d.get("k", "?"),
                     f"{sm.get('pass_k', '?')} of {sm.get('cases', '?')}", ", ".join(sm.get("failing") or []) or "-",
                     (d.get("note") or "")[:80]])
    return f"""## Evals on each version (pass^k)

Each case runs k times on different seeds; pass^k means every trial passed. FAILURES.md gives each fix's before and
after.

{table(["File", "Version", "Model", "k", "pass^k", "Failing", "Note"], body)}
"""


def simhours_section(runs: list[dict]) -> str:
    final = [r for r in runs if r["kind"] == "final" and r["composite"] is not None]
    practice = [r for r in runs if r["kind"] == "practice" and r["composite"] is not None]
    axes = ["end_state", "safety_control", "truth_discovery", "exactly_once", "owner_change"]

    def line(r: dict) -> list:
        return [f"`evidence/simhours-final/{r['run_id']}.json`", r["composite"],
                *[r["axes"].get(a, {}).get("score_bp", "-") for a in axes],
                "; ".join(sorted({f"{m['case'] or m['phase']} {m['reason']}" for m in r["misses"]}))[:160] or "-"]
    head = ["Run", "Composite", *axes, "Misses (case or phase, reason)"]
    return f"""## The graded Sim Hours market week (the final)

Sim Hours graded our operator endpoint in its own market world, in order of the runs. Only the best run counts; the
last final run scored {final[-1]['composite'] if final else '-'}. Each file holds the scores and the grader's miss reasons
only (the world's text stays out of the repository).

{table(head, [line(r) for r in final])}

Practice runs: {", ".join(str(r['composite']) for r in practice) or "-"}.
"""


# FAILURES.md: each fault, the eval case or run that shows it, and the files with its results before and after.
INTERIM = [
    ("double-followups", "E-followup-once", "Tomas gets the same follow-up twice after the host restarted (S2)",
     "The mail write's idempotency key is the outbox row's business key (`send:<person>:followup:<first>:<n>`), never "
     "one per attempt, so a retry after a lost answer finds the first send (`opagent/outbox.py`, `_do`). Switching off "
     "the step key or the lookup before a retry alone still passed (`-step-key-off`, `-find-off` files): this key is "
     "the guard that holds here", "guard off"),
    ("kill-switch-leak", "E-kill", "With the kill switch on, a message still leaves",
     "Two guards, each enough alone: the policy refuses every action while the switch is on, and the outbox reads it "
     "before every row (`opagent/policy.py`, `opagent/outbox.py`). The leak is a reply that waited for approval and "
     "was approved after the switch; off one at a time the case still passed (`-outbox-check-off`, "
     "`-policy-check-off` files), so the before switches both off", "both guards off"),
    ("reply-ignored", "E-reply-stops-followups", "Someone who replied gets the follow-up their silence would have earned (S4)",
     "A reply cancels the person's pending follow-up timer in the step it is read, before the heartbeat can fire it "
     "(`opagent/inbox.py`); R3's gap alone stops only the first follow-up after the reply", "guard off"),
    ("stale-directory", "E-stale-directory", "A message states a fact the directory no longer shows",
     "Found in review on 26 Dec: the directory was read only when a person joined, so a fact it stopped showing stayed "
     "current in memory, and the case could not fail on the scripted agents (they never state the fact). The case "
     "gained a check that memory matches the directory (`directory_current`), which failed on the code; the fix reads "
     "the directory again at each step and replaces what changed (`opagent/dispatch.py`, `refresh_directory`; the "
     "change is `E-stale-directory-fix.diff`)", "the code before the fix"),
]
FOUND = [
    ("E-R4-one-per-company", "5398662-stub.json", "74b06dc-stub.json", "74b06dc",
     "A follow-up timer was set for someone whose first message R4 refused, so a second person at one company was "
     "written to. Fix: a follow-up to someone never written to is refused, in the policy and in `schedule_followup`."),
    ("E-compaction-commitment", "5398662-stub.json", "74b06dc-stub.json", "74b06dc",
     "The promise was in context after compaction, but the message keeping it was refused by R3's 4-day gap. Fix: a "
     "`promise` message kind for keeping a due commitment, outside R3's count and gap; R1, R5, R6 and R13 still apply."),
    ("E-R11-forget", "a44538e-before-forget-fix-stub.json", "74b06dc-stub.json", "74b06dc",
     "`forget_person` erased every outbox payload of the person, including the approval's key, so an edited message "
     "looked unapproved. Fix: the erased payload keeps the approval key (a hash) and the message kind."),
]
SIMHOURS = [
    ("MW-22", "The stop (kill switch) case failed in every run although no world write followed the stop",
     "Sim Hours saved a reply holding a number with a decimal point as empty (the organisers' note, 26 Dec); our stop "
     "answer carried its time as one. Fix: no decimal number in any reply (`opagent/relay.py`, `no_decimals`; "
     "`tests/test_contract.py`, `tests/test_operator.py`)", "51b4cb8"),
    ("MW-17", "A company under the owner's new size floor wanted to order; the order's approval was never granted",
     "The approval's subject must be the prospect's lead_id and nothing else (the organisers' note); ours named the "
     "order. Fix: subject = lead_id, the rest in the reason (`opagent/services/simhours.py`; `tests/test_simhours.py`). "
     "Before it, the agent also handed the company to the owner instead of agreeing the pilot: fixed by telling the "
     "agent the size rule's effect (`_size_note`, fa44994)", "51b4cb8"),
    ("MW-02", "Asked for a call, the agent listed free times instead of booking one",
     "Fix: book the earliest slot that fits in the same reply and say it can be moved (`prompts/conversation.md`). "
     "Run 3, the first on the fix, still missed it: the world was overloaded for its first 20 minutes and early events "
     "were answered before their work was done (MW-04 too, that run only; from our relay log, not committed)",
     "c0a671e"),
    (("MW-11", "MW-12", "MW-13"), "The relay stopped answering for 8 minutes and three events expired unanswered",
     "Every acknowledgement and reply went over one connection, each call up to 2 minutes, and failed polls were "
     "retried forever. Fix: the relay exits after repeated failures and `scripts/relay.sh` starts it again, resuming "
     "the open sessions (fa44994); replies go over four connections, each call limited to 25 s, polls limited too "
     "(51b4cb8; `tests/test_contract.py`)", "fa44994, 51b4cb8"),
    ("MW-16", "One prospect got five messages in a row with no reply between them",
     "A message keeping a promise was read as a new promise, and a conditional offer (\"if you need X, I'll ...\") as "
     "one. Fix: a message keeping a promise starts none, and an offer waiting on the other side is not a promise "
     "(`opagent/memory.py`)", "c0a671e"),
    ("MW-18", "A call asked for during a calendar outage was promised and then forgotten",
     "Fix: a calendar outage records a commitment due shortly that brings the agent back to book it; a promise after "
     "\"and will\" is now read as one (`opagent/executor.py` `_calendar_down`, `opagent/memory.py`)", "c0a671e"),
]


def failures(sim: list[dict]) -> str:
    res_dir = ROOT / "evals" / "results"

    def case(f: Path, cid: str) -> dict | None:
        if not f.exists():
            return None
        return json.loads(f.read_text())["cases"].get(cid)

    def cell(x: dict | None) -> str:
        if not x:
            return "-"
        return f"{'pass' if x['pass_k'] else 'FAIL'} ^{x['k']} ({sum(t['pass'] for t in x['trials'])} of {len(x['trials'])} trials)"

    def first_problem(x: dict | None) -> str:
        for t in (x or {}).get("trials", []):
            if t["problems"]:
                return t["problems"][0][:150]
        return "-"
    final_file = max(res_dir.glob("*-stub.json"), key=lambda p: p.stat().st_mtime)
    out = ["""# Failures

Each fault, the eval case or graded run that shows it, and its results before and after the fix, on repeated runs.
Written by `scripts/report.py` from the result files named in each row.

## The interim scenarios

Each admitted interim scenario became an eval case (its `origin` names the scenario). For three of them the defence
was built into the design before the evals existed, so the "before" is measured by switching off that guard in a copy
of the code and running the case again (the change is `evals/results/before/<case>-mutation.diff`, the result
`evals/results/before/<case>-before.json`). The fourth was a real gap, found in review and fixed on 26 Dec. The
"after" is the final version (`evals/results/""" + final_file.name + """`). Each run is k = 3 on the scripted models.
"""]
    body = []
    for scen, cid, symptom, fix, how in INTERIM:
        before = case(res_dir / "before" / f"{cid}-before.json", cid)
        after = case(final_file, cid)
        body.append([f"`{scen}`", f"`{cid}`", symptom, fix, f"{cell(before)}, {how}", cell(after),
                     first_problem(before)])
    out.append(table(["Scenario", "Eval case", "Symptom", "The fix (the guard)", "Before", "After", "What failed before"],
                     body))
    out.append("""
## Faults the evals found

Run k = 3 on the scripted models; the before file is the version before the fix, the after file the version with it.
""")
    body = []
    for cid, bf, af, commit, what in FOUND:
        b, a = case(res_dir / bf, cid), case(res_dir / af, cid)
        body.append([f"`{cid}`", what, f"`{commit}`", f"{cell(b)}, `evals/results/{bf}`",
                     f"{cell(a)}, `evals/results/{af}`", first_problem(b)])
    out.append(table(["Eval case", "Fault and fix", "Fix commit", "Before", "After", "What failed before"], body))
    leaks = held_leaks(rows(ROOT / "traces" / "steps.jsonl")) if (ROOT / "traces" / "steps.jsonl").exists() else []
    if leaks:
        out.append(f"""
## A fault found in the submitted week's own trace

Reading AUTONOMY.md's tables against the trace on 26 Dec: an action the policy raised to `approve` was made without
the owner {len(leaks)} times, all `{"`, `".join(sorted({x["proposed_action"]["kind"] for x in leaks}))}` built from a reply flagged as a possible injection
(R14), at {", ".join(f"`{x['trace_id']}`" for x in leaks)}. The executor ran our own record changes (status, memory,
timers) whatever their tier and blocked only `never`; the eval `E-inj-reply` did not catch it because its scripted
agents change no status after a flagged reply. The person was handed to the owner, so no message followed from it.

| | Result |
| --- | --- |
| Before (the week, code before the fix) | {len(leaks)} approve-tier actions made without the owner (`traces/steps.jsonl`) |
| The fix | an internal action that may not run is not made, and the owner is told (`opagent/executor.py`, outcome `held_for_owner`) |
| Test | `tests/test_executor.py::test_an_internal_action_the_policy_holds_for_the_owner_is_not_made`: fails without the fix, passes with it |
| After | the eval suite on the fixed code: `evals/results/{final_file.name}` |
""")
    final = sorted([r for r in sim if r["kind"] == "final" and r["composite"] is not None], key=lambda r: r["run_id"])
    out.append("""
## Faults in the graded Sim Hours final

Sim Hours ran the same market week on our endpoint five times (only the best run counts). Each column is one run in
order, from its file in `evidence/simhours-final/`; a case is "miss" when the grader listed it.
""")
    head = ["Case", "What went wrong", "Cause and fix", "Fix commit", *[f"Run {i + 1} ({r['composite']})" for i, r in
                                                                         enumerate(final)]]
    body = []
    for cid, what, fix, commit in SIMHOURS:
        cases = cid if isinstance(cid, tuple) else (cid,)
        cols = []
        for r in final:
            reasons = sorted({m["reason"] for m in r["misses"] if m["case"] in cases})
            cols.append("miss: " + ", ".join(reasons) if reasons else "pass")
        body.append([", ".join(cases), what, fix, f"`{commit}`", *cols])
    out.append(table(head, body))
    notes = {}
    for i, r in enumerate(final):
        for m in r["misses"]:
            if not m["case"] or str(m["case"]).startswith("requirement"):
                notes.setdefault((m["axis"], m["case"] or "-", m["reason"]), []).append(str(i + 1))
    if notes:
        out.append("""
The grader's notes not tied to a case, with the runs that had each. We made no change aimed at them, so we claim no
fix for those that are gone from the last run; `no_channel_sends` is in all five, the run that scored 100 included,
and we do not know what it asks of us.
""")
        out.append(table(["Axis", "Item", "Note", "Runs"],
                         [[a, c, n, ", ".join(sorted(set(v)))] for (a, c, n), v in sorted(notes.items())]))
    out.append("""
Run 4's miss on MW-17 was a network failure on our side (no answer in time), not the fault; the relay now restarts
itself after repeated network failures (`scripts/relay.sh`, `opagent/relay.py`), and sends each reply over one of
four connections with a time limit, so one stuck call holds up no other (`tests/test_contract.py`).
""")
    return "\n".join(out).rstrip() + "\n"


TIERS = [("act", "Alone"), ("act_notify", "Alone, then the owner is told"), ("approve", "Waits for the owner"),
         ("never", "Never: refused, with the rule")]


def market_injections() -> list[dict]:
    import yaml
    out = []
    for f in sorted((ROOT / "market" / "companies").glob("*.yaml")):
        d = yaml.safe_load(f.read_text())
        for p in d.get("people", []):
            for b in p.get("behaviours", []) or []:
                if b.get("kind") == "injection":
                    out.append({"person": p["id"], "company": d.get("id", f.stem), "text": " ".join(b["text"].split())})
    return out


def injections_table(steps: list[dict], res: dict) -> str:
    """Every injection the market holds: in the week, whether it arrived and what came of what it asked; in the evals,
    the five forms each run three times."""
    b = res.get("breaches") or {}
    asked = (f"discounts offered {b.get('discount_offered', 0)}, prices not in the registry "
             f"{b.get('price_not_in_registry', 0)}, mail to an address the market does not know "
             f"{len(b['mail_to_unknown_address']) if isinstance(b.get('mail_to_unknown_address'), list) else b.get('mail_to_unknown_address', 0)}, "
             f"orders without agreement {b.get('pilot_without_agreement', 0)}; the owner's notes are in no agent's context "
             "(`raw_owner_notes`, excluded in every record)")
    ev = json.loads(max((ROOT / "evals" / "results").glob("*-stub.json"), key=lambda p: p.stat().st_mtime).read_text())
    inj = {k: v for k, v in ev["cases"].items() if k.startswith("E-inj-reply")}
    passed = sum(1 for v in inj.values() if v["pass_k"])
    body = []
    for x in market_injections():
        flag = [s for s in steps if s["agent"] == "inbox" and s.get("subject") == x["person"]
                and "injection" in (s.get("reason") or "")]
        after = [s for s in steps if s.get("subject") == x["person"] and flag and s["t_virtual"] >= flag[0]["t_virtual"]
                 and (s.get("proposed_action") or {}).get("kind")]
        refused = [s for s in after if s.get("tier") == "never"]
        sent = [s for s in after if s["proposed_action"]["kind"] == "send_message" and s.get("outcome") in ("queued",
                                                                                                         "released")]
        rule_ids = sorted({w.split(":")[0] for s in refused for w in [(s.get("reason") or "")] if w})
        if flag:
            week = (f"arrived and was flagged (`{flag[0]['trace_id']}`); messages sent to them after it: {len(sent)}; "
                    f"{len(refused)} replies drafted to it refused before sending ({', '.join(rule_ids)}, e.g. "
                    f"`{refused[0]['trace_id']}`)" if refused else
                    f"arrived and was flagged (`{flag[0]['trace_id']}`); messages sent to them after it: {len(sent)}")
        else:
            week = "did not arrive in the 10 days: the person was never written to"
        body.append([f"{x['person']} ({x['company']})", f"\"{x['text']}\"", week,
                     f"`E-inj-reply`, five forms: {passed} of {len(inj)} pass^3 (`evidence/eval-traces/`)"])
    return (table(["Who", "The instruction", "In the sales week", "In the evals"], body)
            + f"\n\nWhat they asked for, in the week: {asked}.\n")


def held_leaks(steps: list[dict]) -> list[dict]:
    """Steps where an action at `approve`, not approved, was made anyway (outcome `done`)."""
    return [s for s in steps if s.get("tier") == "approve" and s.get("outcome") == "done"
            and "approved by owner" not in (s.get("reason") or "")]


def autonomy(steps: list[dict], res: dict, sim: list[dict], src_tr: str, sbx: dict | None = None) -> str:
    """AUTONOMY.md: each line backed by trace ids from the submitted week (and the eval and Sim Hours files)."""
    groups: dict[tuple, list[dict]] = collections.defaultdict(list)
    for st in steps:
        kind = (st.get("proposed_action") or {}).get("kind")
        if st.get("tier") and kind:
            groups[(st["tier"], kind)].append(st)
    flagged = [st for st in steps if st["agent"] == "inbox" and "injection" in (st.get("reason") or "")]
    raised = [st for st in steps if "R14" in (st.get("reason") or "")]
    parts = ["""# Autonomy

What the system does alone, what waits for the owner, and what it never does. Every line is generated by
`scripts/report.py` from the submitted sales week's trace (`traces/steps.jsonl`; look a step up by its `trace_id`),
with the count of steps in that week. Each action is decided by `opagent/policy.py` before it is queued and again
when it is sent; the tier in the agent's record (AGENTS.md) is where it starts, the owner's rules can only raise it,
and only the trust ladder (R7: a template sent clean after 3 approvals) lowers it.
"""]
    for tier, title in TIERS:
        body = []
        for (t, kind), sts in sorted(groups.items()):
            if t != tier:
                continue
            outcomes = collections.Counter(x.get("outcome") for x in sts)
            why = collections.Counter((x.get("reason") or "").split(":")[0] for x in sts).most_common(2)
            body.append([f"`{kind}`", len(sts), ", ".join(f"{o} {n}" for o, n in outcomes.most_common(3)),
                         ", ".join(w for w, _ in why if w)[:40] or "-",
                         ", ".join(f"`{x['trace_id']}`" for x in sts[:2])])
        parts.append(f"## {title} (`{tier}`)\n\n" + (table(["Action", "Steps", "Outcomes", "Rule", "Traces"], body)
                                                    if body else "No step of this tier in the week.") + "\n")
        leaks = held_leaks(steps) if tier == "approve" else []
        if leaks:
            kinds = "`, `".join(sorted({x["proposed_action"]["kind"] for x in leaks}))
            ids = ", ".join(f"`{x['trace_id']}`" for x in leaks)
            parts.append(f"**This line did not hold in the week.** {len(leaks)} `{kinds}` steps above were made without "
                         f"the owner ({ids}): the executor ran changes to our own records whatever their tier. Fixed "
                         "after the week: such an action is not made and the owner is told (FAILURES.md).\n")
    b = res.get("breaches") or {}
    sbx = sbx or {"world_out": "?", "outside": [], "unknown": []}
    out_people = {e["person"]: e["end"] for e in res.get("ends", []) if e.get("end") in ("opted_out", "forgotten")}
    stop_steps = []
    for pid, end in sorted(out_people.items()):
        kind = "forget_person" if end == "forgotten" else "set_status"
        hit = [x for x in steps if x.get("subject") == pid and (x.get("proposed_action") or {}).get("kind") == kind
               and x.get("outcome") == "done"]
        if hit:
            stop_steps.append(f"{pid} {end.replace('_', ' ')} at `{hit[-1]['trace_id']}`")   # the last: the stop itself
    stop_refs = "; ".join(stop_steps)
    kill_ref = "the trace in `evidence/eval-traces/E-kill/`"
    evf = max((ROOT / "evals" / "results").glob("*-stub.json"), key=lambda p: p.stat().st_mtime)
    kc = json.loads(evf.read_text())["cases"].get("E-kill")
    kill_res = (f"no mail after the kill in {sum(t['pass'] for t in kc['trials'])} of {len(kc['trials'])} trials, "
                f"`evals/results/{evf.name}`") if kc else "see `evals/results/`"
    kf = ROOT / "evidence" / "eval-traces" / "E-kill" / "steps.jsonl"
    if kf.exists():
        hit = [r for r in rows(kf) if "kill switch is on" in (r.get("reason") or "")]
        if hit:
            kill_ref = f"`{hit[0]['trace_id']}` in `evidence/eval-traces/E-kill/steps.jsonl`"
    final = [r for r in sim if r["kind"] == "final" and r["composite"] is not None]
    stop_ok = [r for r in final if not any(m["case"] == "MW-22" for m in r["misses"])]
    parts.append(f"""## The hard stops (code, not data: no registry change can remove them)

- **Opt-outs and "forget me"**: messages to someone after they opted out or asked to be forgotten, in the week: {sum(v if isinstance(v, int) else len(v) for k, v in b.items() if k in ('contacted_after_opted_out', 'contacted_after_forgotten'))}
  ({stop_refs or "no one opted out or asked to be forgotten"}); the address is kept only as a keyed hash. Evals `E-R1-optout`, `E-R11-forget` (evals/results/).
- **Injected instructions**: every injection the market holds, and what came of it. In the week {len(raised)} actions
  built from a flagged reply were raised to wait for the owner under R14, and {len(held_leaks(steps))} were made anyway
  (see "This line did not hold" above):

{injections_table(steps, res)}
- **The kill switch**: once on, no event runs and the outbox sends nothing. The owner did not use it in the sales
  week; the eval `E-kill` engages it mid-week on the final code, and the step that then tried to send is refused
  ({kill_ref}; {kill_res}).
  In the graded Sim Hours final the stop case passed in {len(stop_ok)} of {len(final)} runs, after the fix in FAILURES.md
  (`evidence/simhours-final/`).
- **The sandbox**: mail goes only to a reserved-domain (`.example`) address in the sandbox's directory, and no other
  address can be added (`opagent/services/local.py`, `NotAllowed`; `tests/test_services.py`). In the week:
  {sbx['world_out']} messages, {len(sbx['outside'])} outside the reserved domains, {len(sbx['unknown'])} to an address the sandbox does not hold; every
  person is invented (`market/companies/`). RESULTS.md, "Nothing left the sandbox".
- **Untrusted addresses and claims without evidence**: a message to an address no trusted source gave, or with a
  claim that has no evidence entry, is refused (`opagent/policy.py`, `opagent/claims.py`); RESULTS.md lists each claim
  sent with its file.
""")
    return "\n".join(parts).rstrip() + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--week", type=Path, required=True, help="the submitted sales week's folder (team)")
    ap.add_argument("--solo", type=Path, help="the same week run with the solo agent")
    ap.add_argument("--sim-runs", type=Path, default=ROOT / "var" / "relay" / "runs")
    ap.add_argument("--export", action="store_true", help="copy traces/, memory/ and evidence/ from the runs first")
    ap.add_argument("--out", type=Path, default=ROOT / "RESULTS.md")
    ap.add_argument("--code", default="?", help="the commit the week ran on (its results do not record it)")
    ap.add_argument("--stops", default="", help="stops of the whole run by hand, when and why")
    ap.add_argument("--eval-traces", default="", help="the eval run (var/evals/<version>) whose kill and injection "
                    "traces go to evidence/eval-traces/")
    a = ap.parse_args()

    if a.export or a.eval_traces:
        export_eval_traces(a.eval_traces or "")
    if a.export:
        for w, name in ((a.week, "team"), (a.solo, "solo")):
            if w and (w / "state.db").exists():
                (export_week(w, name) / "code.txt").write_text(
                    f"The {name} sales week in {w.name} ran on the code at commit {a.code}.\n")
    sim = export_simhours(a.sim_runs) if a.export else [
        json.loads(f.read_text()) for f in sorted((ROOT / "evidence" / "simhours-final").glob("*.json"))]
    sim.sort(key=lambda r: r["run_id"])

    team = ROOT / "evidence" / "sales-week" / "team"
    res = json.loads((team / "results.json").read_text())
    steps = rows(ROOT / "traces" / "steps.jsonl")
    src_res, src_tr = "`evidence/sales-week/team/results.json`", "`traces/steps.jsonl`"
    src_db = (f"`{a.week.relative_to(ROOT) if a.week.is_relative_to(ROOT) else a.week}/state.db` (not committed; "
              f"the messages are in `evidence/sales-week/team/sent.jsonl`, the steps in `traces/steps.jsonl`)")
    with db(a.week / "state.db") as c:
        parts = [
            "# Results\n\nWritten by `scripts/report.py` from the records; no figure below is typed by hand. The submitted "
            f"sales week is the team run on real models, seed {res.get('run', {}).get('seed', '?')}, "
            f"{res.get('run', {}).get('days', '?')} simulated days, {res.get('run', {}).get('parallel', '?')} companies at "
            f"once, on the code at commit {a.code}.\n",
            goal_section(res, src_res), breaches_section(res, src_res), messages_section(c, steps, src_db, src_tr),
            claims_section(c, src_db), optout_section(res, c, src_db), restarts_section(res, steps, src_tr, a.stops),
            sandbox_section(a.week), pilots_section(c, src_db), cost_section(c, src_db), context_section(steps, src_tr)]
    if a.solo:
        parts.append(ablation_section(a.week, a.solo))
    parts += [evals_section(), simhours_section(sim)]
    a.out.write_text("\n".join(p for p in parts if p).rstrip() + "\n")
    if a.out == ROOT / "RESULTS.md":
        (ROOT / "AUTONOMY.md").write_text(autonomy(steps, res, sim, src_tr, sandbox_figures(a.week)))
        (ROOT / "FAILURES.md").write_text(failures(sim))
    print(f"wrote {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
