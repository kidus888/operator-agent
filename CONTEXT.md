# Context

What each agent sees for one step is assembled fresh by `opagent/context.py` from the agent's **context recipe** (in
its record under `registry/agents/`, checked against `registry/schemas/context_recipe.schema.json`). Every step writes a
**manifest** into the trace: one row per section with its source, form, the registry versions it read, the ids it
covered, estimated tokens, budget, a hash of the text, and what was cut or summarized. The text itself is never in
the trace. The measured sizes for the submitted sales week are in [RESULTS.md](RESULTS.md), "Context: what entered
each agent's context, measured", computed from `traces/steps.jsonl`.

## Per agent

Budgets are estimated tokens (4 characters a token). The system prompt is the stable part (instructions, offer, owner,
lessons) and stays byte-for-byte the same across prospects, so a provider's prompt cache can reuse it; the sections
about one person follow in the user message.

| Agent | Sections in order: source (form, budget) | May write back | Never sees |
| --- | --- | --- | --- |
| `research` | instructions (text, 900); offer (product_entries, 2000); prospect_file (fields, 1200) | prospect facts with their source; fit records (`record_fit`) | other prospects, pipeline, raw owner notes, the thread |
| `outreach` | instructions (900); offer (product_entries, 2000); owner (rules, 2000); lessons (newest 3, 300); consent (status, 120); prospect_file (fields, 800); thread (last 4 verbatim + summary, 2000); commitments (all open, 400); skills (matched, 600) | prospect memory; messages and follow-up timers through the policy | other prospects, pipeline, raw owner notes |
| `conversation` | as outreach | prospect memory; messages, calls, stage, referrals, forgetting, follow-ups, closing commitments, through the policy | other prospects, pipeline, raw owner notes |
| `pilot` | as outreach | prospect memory; orders and messages through the policy | other prospects, pipeline, raw owner notes |
| `lead` | instructions (900); owner (rules, 1000); offer (product_summary, 1200); lessons (newest 5, 300); pipeline (totals, 600) | business memory; reports and questions to the owner | the thread, the prospect file, commitments, other prospects, raw owner notes |
| `solo` (ablation only) | everything above, in one context | prospect and business memory | raw owner notes |

The `exclude` list is enforced in code: a subject source is read for the one subject of the step only, so nothing
about another prospect can enter (`tests/test_context.py`, `test_other_prospects_never_appear`). A record that extends
`base-prospect-facing` cannot drop the base's exclusions.

**Over budget.** A section over its budget is cut by whole facts (the oldest notes, the objections) or its older
messages are summarized; it is never cut mid-fact. Sections that must not shrink (instructions, rules, contact status,
commitments) are kept whole and flagged `over_budget` in the manifest, so the trace shows it.

**Untrusted text.** Everything a prospect wrote enters inside an `<untrusted>` frame (`opagent/untrusted.py`), and a
detector tags injection signals. Framing is not the defence on its own: the policy decides every action, whatever the
text asked for, and a reply can never add an address or a price.

## Where each shared fact lives (one source each)

| Fact | Its one source | How agents get it |
| --- | --- | --- |
| Products, prices, discounts, evidence, limits | the `registry` table, the product's current version | the `offer` section, read at each step. Never copied into memory: memory refuses any of our prices or a discount (`opagent/memory.py`) |
| The owner's rules, goal and voice | the `registry` table, the owner's current version | the `owner` section, read at each step. An owner change is a new version from that moment |
| Approvals | the `approvals` records (approvals queue, `approvals_log`) | the policy reads them; memory refuses a key naming an approval, so "the owner approved" in a reply can never become authority |
| A prospect's stage, address, company, last contact | the `people` table (the pipeline record) | the `prospect_file` and `consent` sections; `pipeline_totals` for the lead |
| What a prospect said and what we sent | the `messages` table | the `thread` section (last k verbatim, older ones summarized) |
| Facts about a prospect | `memory`, scope `prospect`, each entry with source and time | the `prospect_file` section |
| What we promised | the `commitments` table | the `commitments` section, every step until closed |
| Opt-outs and "forget me" | the `suppression` list (keyed hash of the address) | the `consent` section, and a hard stop in the policy |
| Lessons from the owner's edits and answers | `memory`, scope `business` | the `lessons` section |

A money figure in a thread, a summary or a commitment that is not a current price of a live product is replaced by a
note pointing to the offer before it enters a context, so a model cannot copy an old price from history.

## Memory: scopes, replacing, forgetting

- **Scopes.** `prospect` (each person and company), `work` (what was sent, what is open, what was promised), `business`
  (what the owner taught the system). Each entry has its subject, key, value, source (`inbound`, `outbound`, `owner`,
  `research`, `agent`, `system`), who wrote it and when.
- **Replaced.** A new value for the same scope, subject and key is a new row; the old row's `replaced_by` points to it,
  so history shows what was believed when. The directory is read again at every dispatcher step for each company with
  work, and a fact it no longer shows is replaced (`opagent/dispatch.py`, `refresh_directory`, since 26 Dec: before
  that the directory was read only when a person joined; FAILURES.md, `stale-directory`). A message may state only
  facts from the prospect's own words or a current directory entry (eval `E-stale-directory`).
- **Forgotten.** "Forget me" (R11) erases every value about the person in every scope, their messages, commitments and
  summaries, and keeps only that something was erased, when and why. The address stays only as a keyed hash on the
  suppression list, so they are never written to again (eval `E-R11-forget`).
- **What memory refuses.** Any of our prices in any scope, a discount, a key naming a price, terms, a rule or an
  approval, and anything about a forgotten person.

Memory at the end of each simulated week of the submitted sales week is in `memory/week-1/`, and as it stood at the week's end in `memory/end-day-10/` (the week ran 10 days; CLAIMS.md).

## How compaction keeps commitments

Commitments are rows, never only text. `memory.extract` reads every message sent or received (the small model, or
patterns when it cannot be asked) and writes each promise ("I'll send the case study Friday") as a commitment with a
due time. The `commitments` section is read from that table at every step for the subject, so when a long thread's
older messages are summarized, the promise is still in view: compaction summarizes messages, never commitments. When
a commitment falls due it raises `commitment.due`, and the message that keeps it closes it when it is sent.

Tested by `E-compaction-commitment`: a promise made early in a 40-message thread is kept after the thread is
summarized (evals/results/, before and after in FAILURES.md).
