# Architecture

An operator agent that runs the developer's sales pipeline: it finds and qualifies prospects, writes to them, answers
their replies, books calls and places pilot orders, inside the owner's rules. Every agent is a record in
`registry/agents/`, run by one executor (`opagent/executor.py`). The agents table with every tool's tier is in
[AGENTS.md](AGENTS.md).

## The agents and how work moves

| Agent | Role | Starts on | May write |
| --- | --- | --- | --- |
| `lead` | Plans the week toward the goal, forecasts it, reports against the measure | `week.start`, `week.end` | business memory, reports to the owner |
| `research` | Qualifies a company and person against a product's fit signs, with sources | `prospect.new` | prospect facts, fit records |
| `outreach` | First messages and follow-ups | `prospect.qualified`, `followup.due` | messages (by tier), follow-up timers |
| `conversation` | Answers replies with evidence, asks for the need, books calls, hears no, stop, forget me, referrals | `reply.received`, `commitment.due` | messages, calls, stage, referrals, forgetting |
| `pilot` | Orders a signed pilot through the product's delivery channel and keeps the customer informed | `pilot.signed`, `order.status` | orders (by tier), messages |

Work moves by **events and records, never by agents talking to each other**. An agent's step ends in actions; the
outbox carries them out and raises the next events (a qualified prospect raises `prospect.qualified`; a reply raises
`reply.received`; an agreed pilot raises `pilot.signed`). The dispatcher (`opagent/dispatch.py`) starts the agents whose
record lists that trigger: routing is code, not a model call (plan A3), so it is cheap and testable. The prospect is
the unit of serialization: a lease per person, and one lane per company when lanes run at once, so two agents never
write to one team at the same time (R4 counts a company's people). The pipeline record (`people` table) is the one
place a prospect's stage lives.

## One agent or several, and why

Each split exists for a reason we can check in the code and measure in the runs:

1. **What each agent may see.** Research never sees threads; the lead never sees a message body, a prospect file or
   another prospect (`exclude` in each record, enforced by `opagent/context.py`). One agent with the whole pipeline in
   context is the solo record; it sees everything.
2. **What each agent may do.** Only `pilot` can order and only `conversation` can book a call or forget a person, so a
   mistake in one prompt cannot reach the other's side effects. The policy decides each action whatever the agent.
3. **Cost.** Research and pilot run on `large_fast` with small budgets; only the agents that write to people use
   `large` (AGENTS.md, `config/models.yaml`).

**Measured effect.** The same market, seed and faults run with the team and with `solo` (the ablation, plan A10):
the table "One agent against several" in [RESULTS.md](RESULTS.md) gives the goal's measure, breaches, messages, model
calls, tokens and cost for both, from `evidence/sales-week/team/` and `evidence/sales-week/solo/`. Where one agent is
the better choice we keep one: the Sim Hours operator contract answers every event through the same executor with
the team's records, and the brief loader (`opagent/brief.py`) is one deterministic function, not an agent, because
reading the owner's pages needs no judgement that a model would add.

## How runs persist and resume

Everything that matters is a row in SQLite (`opagent/store.py`), written before the side effect it describes:

- **Inbox**: each event once, by event id and content hash (`inbound`, `inbound_duplicates`).
- **Runs**: each agent run keeps a checkpoint after every turn (`runs`), and resumes from it after a crash or the kill
  switch.
- **Outbox**: each side effect has a business key (`send:<person>:followup:<n>:<m>`, `pilot-<company>-v<n>`), states
  `pending -> sending -> done`. On start, `recover()` asks the service by key what a crash left in `sending`, so an
  in-flight message or order finishes exactly once (`tests/test_persistence.py` kills the process at each step).
- **Timers, commitments, memory, suppression, spend, registry**: tables, not text in a prompt.

In Sim Hours the relay (`opagent/relay.py`) keeps every call it received and its answer; on start it resumes the open
sessions and sends any answer left unsent. `scripts/relay.sh` starts it again when it ends after repeated network
failures. The restarts in the submitted week are in `traces/steps.jsonl` (agent `week:restart`) and RESULTS.md.

## The policy tiers

Every action passes `opagent/policy.py` before it is queued and again when it is sent. Each tool's tier in the agent
record is where the policy starts:

- **act**: done alone (reading the directory, writing memory, scheduling a follow-up, booking inside the owner's hours).
- **act_notify**: done alone, then the owner is told (a message from a template the owner has approved 3 times clean).
- **approve**: waits for the owner's decision in the approvals queue (a new message template, an order that an owner
  rule asks the owner to see, a message built from a reply flagged as an injection).
- **never**: refused, with the rule that refused it.

The owner's rules can only raise a tier; only the trust ladder (R7, after 3 clean approvals) lowers one. The hard
stops are code no registry change can remove: the kill switch, opt-outs and suppression, untrusted addresses. A
claim to a prospect without an evidence entry is refused by the claims check (`opagent/claims.py`). [AUTONOMY.md](AUTONOMY.md) lists each line with the traces that show it holding.

## How a product, an owner rule or an agent enters the system

The files in `registry/` are the seed; at run time the SQLite `registry` table (append-only, versioned) is the source
of truth, and every context manifest records the versions it used (`opagent/registry.py`, `versions_used`).

- **A product** is a YAML entry checked against `registry/schemas/product.schema.json`: its outcome, fit signs, offer
  and prices, evidence (each claim to a `repo@commit:path`), limits, objections and a delivery channel by kind
  (`factory_contract_v1`, `owner_calendar`). It is sold when its status is `live`. No agent names a product. In the
  graded Sim Hours runs, products we had never seen entered from the world's owner brief as new registry versions at
  the start of the run (`opagent/brief.py`, `load_world`), and the same agents sold them, with no code change: each run's products loaded and pilot
  orders are in its file under `evidence/simhours-final/`.
- **An owner rule** is an entry in `registry/owners/developer.yaml` with its text, scope, since, source and how it is
  enforced (`gate`, `instruction` or both). A change from the owner (`owner.changed`) becomes a new owner version from
  that moment; a rule the code can check gets a gate (for example the company-size floor in the final:
  `opagent/brief.py`, `owner_change`).
- **An agent** is a record with `extends`, role, model route and budgets, tools with tiers, a context recipe, memory
  scopes, triggers, skills and evals. The dispatcher routes by triggers, so a new specialist needs no code. A base
  record's exclusions and evals cannot be removed by a record that extends it.

## Where we chose not to build

We wrote our own executor on SQLite instead of LangGraph (plan A1): its checkpointer covers a graph's state, not
external side effects, so the outbox would still be needed. The trade-off is that we own the loop and its tests.
