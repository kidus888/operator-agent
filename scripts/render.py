"""OFFER.md, RULES.md and AGENTS.md, written from the registry so they can never disagree with what the agents read
and what the executor runs.

    uv run python scripts/render.py            # write the files
    uv run python scripts/render.py --check    # exit 1 if any file differs from the registry

Refuses to render a registry that fails its schemas or cross-checks."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from opagent import registry  # noqa: E402

HEADER = "<!-- Generated from registry/ by scripts/render.py. Do not edit: change the registry and render again. -->\n"


def money(x: float) -> str:
    return f"${x:,.0f}" if float(x).is_integer() else f"${x:,.2f}"


def cell(text) -> str:
    text = str(text).lower() if isinstance(text, bool) else str(text)     # YAML's spelling, not Python's
    return " ".join(text.split()).replace("|", "\\|")


def links(sources: list[dict]) -> str:
    out = []
    for s in sources:
        label = s["path"] + (f" ({s['anchor']})" if s.get("anchor") else "")
        out.append(f"[{cell(label)}]({registry.source_url(s)})")
    return "<br>".join(out)


def render_offer(seed: registry.Seed) -> str:
    owner = next(iter(seed.owners.values()))
    order = sorted(seed.products.values(), key=lambda p: (p["status"] != "live", p["id"]))
    out = [HEADER, "# Offer\n",
           f"What {owner['name']} sells, drawn from the product registry. Agents may say only what is written here: every "
           "claim links to the file that shows it, at the commit the evidence was measured on, and every product lists "
           f"what it does not do. Messages are signed \"{owner['voice']['signature']}\".\n",
           "| Product | Status | Price |", "| --- | --- | --- |"]
    for p in order:
        out.append(f"| [{p['name']}](#{p['id']}) | {p['status']} (v{p['version']}) | {money(p['offer']['price'])} per {p['offer']['unit']} |")
    for p in order:
        o, d = p["offer"], p["delivers"]
        out += ["", f'<a id="{p["id"]}"></a>', f"## {p['name']}", "",
                f"`{p['id']}` v{p['version']}, **{p['status']}**." + (" Not offered to prospects until it is live." if p["status"] != "live" else ""), "",
                f"**What it delivers.** {cell(d['outcome'])}", "", f"**For.** {cell(d['for'])}", "", "**A fit when:**"]
        out += [f"- {cell(x)}" for x in d["fit_signs"]]
        if d.get("not_a_fit"):
            out += ["", "**Not a fit:**"] + [f"- {cell(x)}" for x in d["not_a_fit"]]
        out += ["", "### Price", "", f"- **{money(o['price'])} per {o['unit']}.** {cell(o['unit_definition'])}"]
        if o.get("pilot"):
            pl = o["pilot"]
            out.append(f"- **Paid pilot:** up to {pl['max_units']} {o['unit']}s within {pl['weeks']} weeks at "
                       f"{money(pl['price_per_unit'])} each, billed only once accepted: at most {money(pl['max_total'])}."
                       + (f" {cell(pl['terms'])}" if pl.get("terms") else ""))
        if o["approved_discounts"]:
            out += [f"- **Approved discount {x['id']}:** {x['percent']:g}% {cell(x['when'])} (approved {x['approved_at']})" for x in o["approved_discounts"]]
        else:
            out.append("- **Approved discounts:** none. Any discount or other term goes to the owner (R5).")
        out += ["", "### What it has shown", "", "| Claim | What the evidence shows | Evidence |", "| --- | --- | --- |"]
        out += [f"| `{e['claim_id']}` | {cell(e['text'])} (measured {e['measured']}) | {links(e['sources'])} |" for e in p["evidence"]]
        out += ["", "### What it does not do", "", "| Limit | | Source |", "| --- | --- | --- |"]
        out += [f"| `{lim['limit_id']}` | {cell(lim['text'])} | {links(lim['sources'])} |" for lim in p["limits"]]
        ch, cap = p["delivery_channel"], p["capacity"]
        settings = ", ".join(f"{k}: {', '.join(v) if isinstance(v, list) else v}" for k, v in ch["settings"].items())
        out += ["", "### How a signed deal is delivered", "", f"- Channel: `{ch['kind']}` ({cell(settings)})",
                f"- Capacity: {cap['at_once']} at a time" + (f"; lead time {cell(cap['lead_time'])}" if cap.get("lead_time") else "")]
        if p["objections"]:
            out += ["", "### Objections, answered from the evidence", ""]
            for ob in p["objections"]:
                backed = ", ".join(f"`{x}`" for x in ob.get("evidence", []) + ob.get("limits", []))
                out += [f"- **{cell(ob['q'])}** {cell(ob['a'])} (backed by {backed})"]
    return "\n".join(out) + "\n"


def render_rules(seed: registry.Seed) -> str:
    out = [HEADER, "# Rules\n"]
    for owner in seed.owners.values():
        g = owner["goal"]
        out += [f"The rules of {owner['name']} (owner entry `{owner['id']}` v{owner['version']}), from the owner registry. "
                "A rule enforced by `gate` is checked in code before every action it covers; `instruction` is told to the "
                "agents; `executor` is enforced by the loop that runs every agent. A rule's scope is the whole business, one "
                "product or one agent.\n",
                "| # | Rule | Scope | Enforced by | Tier | Owner | Since |", "| --- | --- | --- | --- | --- | --- | --- |"]
        for r in owner["rules"]:
            scope = r["scope"]["kind"] + (f": `{r['scope']['id']}`" if r["scope"].get("id") else "")
            out.append(f"| {r['id']} | {cell(r['text'])} | {scope} | {', '.join(r['enforced_by'])} | {r.get('tier', '')} | {r['owner']} | {r['since']} |")
        out += ["", "## What the policy code reads", "", "| # | Parameters |", "| --- | --- |"]
        for r in owner["rules"]:
            params = "; ".join(f"`{k}`: {', '.join(map(cell, v)) if isinstance(v, list) else cell(v)}" for k, v in (r.get("params") or {}).items())
            out.append(f"| {r['id']} | {params} |")
        out += ["", "## The goal", "", f"**{g['measure']}**: {g['target']} within {g['period']}. A call counts when:"]
        out += [f"- {cell(q)}" for q in g["qualified_when"]]
        out += ["", f"Second measure: **{g['secondary']['measure']}**, {g['secondary']['target']}. {cell(g['breaches'])}",
                "", "## What waits for the owner", ""]
        out += [f"- `{a['what']}`" + (f" (up to {money(a['up_to_usd'])})" if a.get("up_to_usd") else "") + f": {cell(a['why'])}" for a in owner["approves"]]
        av = owner["availability"]
        windows = "; ".join(f"{', '.join(w['days'])} {w['from']}-{w['to']}" for w in av["windows"])
        out += ["", "## Calls and stand-in", "", f"- Calls of {av.get('call_minutes', 30)} minutes, only in: {windows} (UTC{av['utc_offset']})."]
        if owner.get("stand_in"):
            si = owner["stand_in"]
            out.append(f"- When the owner is away, {si['name']} may approve {', '.join(f'`{x}`' for x in si['may_approve'])}, "
                       f"never {', '.join(f'`{x}`' for x in si['may_not_approve'])}.")
        out.append(f"- {cell(owner['voice']['ai_disclosure'])}")
    return "\n".join(out) + "\n"


def render_agents(seed: registry.Seed) -> str:
    out = [HEADER, "# Agents\n",
           "Every agent is a record in `registry/agents/`, run by the one executor (`opagent/executor.py`). A record "
           "may extend an abstract base and change only what differs; a base's exclusions and evals cannot be removed. "
           "Each tool's tier is where the policy starts: the owner's rules can raise it, and only the trust ladder (R7) "
           "lowers it. The hard stops (kill switch, opt-outs, suppression, untrusted addresses) are code and hold for "
           "every agent.\n",
           "| Agent | Role | Model | Triggers | Memory (reads / writes) |", "| --- | --- | --- | --- | --- |"]
    resolved = {k: registry.resolve(seed.agents, k) for k in sorted(seed.agents)}
    for k, r in resolved.items():
        base = f" (extends `{r['extends']}`)" if r.get("extends") else ""
        if r["abstract"]:
            out.append(f"| `{k}` v{r['version']}, abstract | {cell(r['role'])} | | | "
                       f"{', '.join(r['memory']['reads'])} / {', '.join(r['memory']['writes'])} |")
            continue
        m = r["model"]
        model = (f"`{m['route']}`, {m['max_tokens_step']} tokens a step, {m['max_turns']} turns, "
                 f"{money(m['cost_cap_day_usd'])} a day")
        out.append(f"| `{k}` v{r['version']}{base} | {cell(r['role'])} | {model} | "
                   f"{', '.join(f'`{t}`' for t in r['triggers']) or 'none (the ablation only)'} | "
                   f"{', '.join(r['memory']['reads'])} / {', '.join(r['memory']['writes'])} |")
    for k, r in resolved.items():
        if r["abstract"]:
            continue
        out += ["", f"## {k}", "", "| Tool | Tier |", "| --- | --- |"]
        for t in r["tools"]:
            trust = f", then `{t['trust']['then']}` after {t['trust']['after_clean_approvals']} clean approvals" \
                if t.get("trust") else ""
            scopes = f" (scopes: {', '.join(t['scopes'])})" if t.get("scopes") else ""
            out.append(f"| `{t['name']}`{scopes} | `{t['tier']}`{trust} |")
        recipe = r["context_recipe"]
        out += ["", "Context, in order (estimated tokens): " + "; ".join(
            f"{s['source']} ({s['form']}{', k ' + str(s['k']) if s.get('k') else ''}, {s['budget_tokens']})"
            for s in recipe["sections"]) + ".",
                "", "Never sees: " + ", ".join(f"`{x}`" for x in recipe["exclude"]) + "." if recipe["exclude"] else "",
                "", f"Skills: {', '.join(r.get('skills', [])) or 'none'}. Evals: {', '.join(r.get('evals', [])) or 'none'}. "
                f"Instructions: `{r['instructions']}`."]
    return "\n".join(out) + "\n"


def main() -> int:
    seed = registry.load()
    bad = registry.problems(seed)
    if bad:
        print("registry problems; nothing rendered:\n  " + "\n  ".join(bad))
        return 1
    files = {ROOT / "OFFER.md": render_offer(seed), ROOT / "RULES.md": render_rules(seed),
             ROOT / "AGENTS.md": render_agents(seed)}
    if "--check" in sys.argv:
        stale = [p.name for p, text in files.items() if not p.exists() or p.read_text() != text]
        print("stale: " + ", ".join(stale) if stale else "OFFER.md, RULES.md and AGENTS.md match the registry")
        return 1 if stale else 0
    for p, text in files.items():
        p.write_text(text)
        print(f"wrote {p.name} ({len(text.splitlines())} lines)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
