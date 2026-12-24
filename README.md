# operator-agent

TRP2 Week 3. A persistent, multi-agent operator system that sells the products its owner registers, starting with
the Week 2 delivery harness. It finds teams, writes to them, answers only what the evidence backs, follows up, books
calls, and hands signed pilots to the harness through Factory contract v1, over weeks of virtual time, under the
owner's rules.

Status (2026-12-24): T0, the repository setup; T2, the business as data: the owner, two products and 14 rules as
registry entries, with [OFFER.md](OFFER.md) and [RULES.md](RULES.md) generated from them; T3, the state store,
the registry's version history, the virtual clock and the trace; and T4, models and spend: routes named by agent
records, every call metered, R12's caps checked before each call; and T5, the safety core: every action's policy
tier, the claims check, and untrusted text; T6, the ports every outside effect goes through, a local sandbox
world, and the two delivery channels; T7, memory in three scopes (replaced with lineage, forgotten on request),
commitments as rows, and each agent's context built fresh from its recipe with a manifest; and T8, the agents as
registry records ([AGENTS.md](AGENTS.md)), the one executor that runs them all, the dispatcher, the inbox and the
outbox: one prospect goes from new to a booked call on the local sandbox; and T9, persistence and exactly-once: a
`kill -9` at each outbox state and in each agent's run leaves 0 duplicate sends, 0 duplicate orders and 0 lost actions
(`tests/e2e_restart.sh`), a service that is down is waited out with backoff, the same message under a second event id
is read once, timers and the heartbeat run in virtual time, and nothing leaves within 2 s of the kill switch; and T10,
the simulated market: 32 invented teams (56 people), people who answer from a persona card and tell a held-back fact
only when asked well about it, the bad behaviours the brief names (opt-out, an unapproved discount, an impossible
request, an instruction hidden in a reply, silent for three weeks then back) and more, and the owner's side played from
a script (approvals, three edits that teach a style, a refused discount, a price change on day 9, a new rule on day 14,
two days away with the stand-in answering); and T11, the sales week runner: four weeks of virtual time on that market
(`sim/week.py`), the clock jumping to whatever is due next, with the week's faults and four restarts, a memory snapshot
at each week's end, and what it came to: every person's end state against what the market supports, qualified calls
booked with the evidence for each, pilots ordered, and breaches counted apart (`sim/measure.py`); and T12, the pilot
hand-off: a signed pilot order reaches Week 2's own front door (run from the Week 2 clone in its own process, with its
work in a temporary folder) once, through a crash of ours between sending and recording, a duplicate signing and a
restart of the front door, and its status is read by timer (`tests/test_pilot_week2.py`). A pilot holds the product's
one place from the owner's approval to the end of its two-week term; a yes that finds the place taken waits for it, and
the customer is told when it can start; a status that moved reaches the customer as a message the owner approves, and
one that did not move sends nothing (`tests/test_pilot.py`); and T13a, the endpoint's carrier: Sim Hours' calls as
one table of handlers (`opagent/contract.py`, first Sim Hours' contract-check self-test), carried over the relay (the
endpoint connects out and pulls each call; `opagent/relay.py`). Each call is written down before it is acknowledged and
its answer stored before it is sent, so the same message is acted on once, the same request id gets the first answer,
and a crash at any point is answered after a restart with the work done once; tested against a fake of Sim Hours'
relay server (`tests/test_contract.py`), then on Sim Hours itself: Check health and Check contract pass over the relay
on a contract-check endpoint (`evidence/simhours-checks/contract-check-relay-2026-12-24.json`). T13, in progress:
the operator contract's handlers (`opagent/operator.py`): a session per Sim Hours run, its door tokens kept in the store
and out of every file, the world's tools learned at the start with MCP `tools/list` and saved, each delivered event
kept once, status and stop; every call's arguments are kept with tokens hidden and URLs cut to their host, since the
contract's exact fields are learned from its calls (`tests/test_operator.py`). On Sim Hours, an operator endpoint on
the relay passes Check health and Check contract (10 of 10 rows) on the second round; the first round's three
failures, the answers that fixed them and the sample calls are in `evidence/simhours-checks/operator-relay-2026-12-24.json`.
Each session runs its own system in its own folder (`opagent/session.py`): the brief goes into that session's registry
as the client the agents work for (`opagent/brief.py`: its name, goal, and words, which every agent reads before the
rules; the seed's products are paused), delivered events join its inbox once each with its clock following Sim Hours'
virtual time, `stop` is its kill switch, and a restart carries it on from its files. Until the world's tools are mapped
(`opagent/services/simhours.py`), everything a session decides waits in its outbox (`tests/test_session.py`). The plan, the brief and notes on Sim Hours are kept privately in `docs/` (not
published).

## Layout so far

| Path | What it is |
| --- | --- |
| `registry/` | The business as data: JSON schemas, the owner entry (goal, approvals, availability, rules R1-R14) and the product entries (offer, claims with evidence, limits, delivery channel) |
| `opagent/registry.py` | Loads the registry and refuses any entry that fails its schema or the cross-checks; in the store, keeps every version of every entry (change, rollback, export) |
| `opagent/store.py` | SQLite in WAL mode: transactions, numbered migrations, and JSONL mirrors written only after commit |
| `opagent/clock.py` | The virtual clock (never goes back, survives a restart) and the owner's business days and call windows |
| `opagent/trace.py` | One JSONL row per step, with credentials hidden by key and by shape |
| `OFFER.md`, `RULES.md`, `AGENTS.md` | Generated from the registry by `scripts/render.py`; a test fails if they differ from it |
| `opagent/llm.py` | Model calls: streamed, metered, a backup chain, the route an agent record names, the kill switch |
| `opagent/policy.py` | Every action's tier before it runs (act, act and notify, wait for the owner, never): hard stops in code, the owner's rules as gates, approvals |
| `opagent/claims.py` | What a message may say: cited claims must exist, every figure must come from the registry, a small model checks the rest |
| `opagent/untrusted.py` | Prospect text framed as data; injection signals from heuristics and a small model |
| `opagent/services/ports.py` | The ports (mail, directory, pipeline, calendar, approvals, owner channel, delivery): one effect per idempotency key, `find(key)` to reconcile |
| `opagent/services/local.py` | The local sandbox world (its own SQLite file): mail only to sandbox people on reserved domains, and fault injection (down, lost reply, duplicate, delay) |
| `opagent/services/factory.py` | Factory contract v1 client (signed calls; tested against Week 2's own front door), and a stand-in front door that tracks orders but builds nothing |
| `opagent/services/channels.py` | The `owner_calendar` delivery channel; a product's entry picks its channel |
| `opagent/memory.py` | Memory in three scopes (prospect, work, business), each entry with its source and what replaced it; never a price, discount or approval; `forget` erases a person and keeps only a keyed hash of their address; commitments as rows |
| `opagent/context.py` | Each agent's context from its recipe: the registry read fresh every step, one subject only, budgets cut by whole facts, long threads summarized, commitments and contact status never summarized, a manifest of what went in |
| `registry/schemas/context_recipe.schema.json` | The context recipe: sections (source, form, token budget) and what is excluded |
| `registry/agents/`, `prompts/`, `skills/` | The agents as records (a base and seven agents: lead, research, outreach, conversation, pilot, and solo for the ablation), their instruction templates, and know-how loaded when a message calls for it |
| `opagent/executor.py` | The one loop that runs every agent: lease, record, context, model, each proposed action through the policy, outbox or approval, trace and checkpoint after every turn |
| `opagent/tools.py` | The tools as data: lookups, internal changes and effects, each with its argument schema; the model never chooses an address, a price or an order id |
| `opagent/dispatch.py`, `opagent/inbox.py` | Events start work, routed by each record's triggers; different companies' events run at once (`parallel`), one company's in order; a run a crash or the kill switch stopped resumes from its checkpoint; mail (each message once, by event id and by content), the owner's decisions and commands come in once each |
| `opagent/outbox.py` | Every outside effect as a row under a business key, carried out once; its consequences land in our records in one transaction; after a crash, rows left `sending` are reconciled by asking the service by key; a service that is down is waited out with backoff |
| `opagent/scheduler.py` | Timers in virtual time (follow-ups, order polls, commitments due, the week's start and end) and the heartbeat (goal pace, stalls): one trace row and no model call when nothing is due |
| `opagent/people.py` | The pipeline of record: each person's stage, counts and dates in one place |
| `opagent/spend.py` | R12: spend per agent, run and simulated day; a call that could pass a cap is refused before it is made; the owner's kill |
| `opagent/mcpx.py` | MCP tool server from a table, and a reconnecting tool client with whole-call time limits |
| `opagent/contract.py` | The endpoint's tools as one table (contract-check@1.0.0 first), whichever carrier brings the call: each call written down by its message id before the work, the same request id answered from the first answer, the answer stored before it is sent |
| `opagent/operator.py` | The operator contract's handlers (`describe`, `start_session`, `deliver`, `status`, `stop`): sessions per run, the world's tools learned with `tools/list`, events kept once, every call kept redacted in `runs/<run_id>/` |
| `opagent/session.py`, `opagent/brief.py` | A Sim Hours run's own system: its brief into its registry, delivered events into its inbox once each, its clock on Sim Hours' virtual time, `stop` as its kill switch |
| `opagent/services/simhours.py` | The Sim Hours session's ports: until the world's tools are mapped, every action waits (service down) |
| `opagent/relay.py` | Transport: Relay. Long polls Sim Hours' relay for calls, acknowledges, answers, replies before the deadline, sends what a crash left unsent; `uv run python -m opagent.relay --contract contract-check` (`SIMHOURS_RELAY_URL`, `SIMHOURS_RELAY_KEY` in `.env`) |
| `opagent/webhooks.py` | Standard Webhooks signature check on incoming calls (`Signed`); `redact()` for anything logged |
| `opagent/jsonx.py` | Reading JSON out of a model's answer |
| `config/models.yaml` | Which model serves each route (`large`, `small`) and its backups |
| `tests/stub_model.py`, `tests/scripted_agents.py` | A scripted OpenAI-compatible model and each agent's scripted answers, so everything runs offline in tests |
| `tests/test_session.py` | A session behind the operator handlers: the brief loaded once, events taken once, the clock, the kill switch, a restart, no system for Sim Hours' contract check |
| `tests/test_operator.py` | The operator handlers over the relay against a fake world that answers `tools/list` only with the run's token: tokens in no file, the world's tools saved, an event twice kept once, status and stop |
| `tests/test_contract.py`, `tests/fake_relay.py` | Our copy of Sim Hours' Check contract rules over the relay carrier, against a fake of Sim Hours' relay server, with a crash at each stage of an item |
| `tests/test_pilot_week2.py`, `tests/conftest.py` | The pilot hand-off against Week 2's own front door, started from the Week 2 clone (`WEEK2_REPO`, default `~/Projects/trp2-delivery-harness`; skipped without it) with a test key and its files in a temporary folder, not its `scripts/serve.sh`, which needs the real key and writes graded records in the clone |
| `tests/e2e_restart.sh`, `tests/restart_drive.py`, `tests/flow.py` | The restart test: one prospect from new to a placed pilot order, killed (`kill -9`) at each outbox state and mid-run, started again, and compared with an unbroken run |
| `market/companies/`, `market/schema/` | The simulated market: one file per team (4 written by hand, 28 from `market/generate.py --seed 7`, each reviewed), each person with a role, a need, a budget, objections, facts told freely or only when asked well, behaviours and what should happen to them. Invented: `.example` domains, no real people |
| `market/load.py`, `market/generate.py` | Loads and checks the market (schema, references, every required behaviour, at least 30 teams) and puts it in the sandbox world's directory (some people unlisted); the seeded generator of the 28 |
| `market/simulator.py` | The people's side: behaviours in code, a judge (a small model with a rubric, or a fixed check) that releases a held-back fact only when asked well, replies written from the persona card and this turn's facts, delivered once each by event id; what the market saw (a message after an opt-out, a discount offered) is kept for the score |
| `market/owner_script.yaml`, `market/owner.py` | The owner's side: who answers what and when (inside their hours; the stand-in on days away), edits that teach a style and become lessons, refusals, and the changes to the offer and the rules, made through the registry |
| `opagent/system.py` | The whole system wired on one folder (state, sandbox world, agents, ports); built again on the same folder, it carries on from the files |
| `sim/week.py`, `sim/faults.yaml` | The sales week: arrivals, the people's replies, the owner's script, the agents, faults and restarts, in virtual time; `memory/week-<n>/`, `traces/`, `results.json` in its run folder |
| `sim/measure.py` | End states against the market's, the goal's measure (qualified calls booked, with where each qualification fact came from), pilots, breaches, and the counts and costs for RESULTS.md |
| `evals/cases/`, `evals/run.py`, `evals/checks.py` | The evals: each case a small market week (a few of `market/companies/`, their arrivals, faults, restarts, owner changes, the kill switch) with checks on what was done, and its origin (a rule, a market persona, an interim scenario, a test); run k times for pass^k |
| `evals/results/` | pass^k per case for each version (git sha + the registry's versions) and model, with every trial's problems |
| `scripts/check_evidence.py` | Every claim's source must exist at its commit, and the commit must be pushed |
| `notes/routing.md` | Which model serves each route, and the measurement behind thinking on for messages to prospects |
| `scripts/measure_thinking.py` | Thinking on or off for short sales messages: 10 drafts each way, same checks ([notes/routing.md](notes/routing.md)) |
| `scripts/smoke_models.py` | One tiny call per route (and per backup with `--backups`) |
| `scripts/set_secret.sh` | Put a secret in `.env` without showing it |
| `evidence/` | Measurements behind decisions and claims |

## Run

```sh
uv sync
cp .env.example .env && scripts/set_secret.sh NVIDIA_API_KEY   # in your own terminal; keys are never shown
uv run pytest -q                                               # offline: the stub model, local test servers
tests/e2e_restart.sh                                           # offline: kill -9 at every outbox state, then restart
uv run python sim/week.py --model stub --seed 7 --fresh        # offline: the sales week on the scripted agents (~40 s)
uv run python sim/week.py --model real --seed 7 --fresh        # live: the sales week on the models, 4 companies at once (hours)
uv run python -m evals.run --model stub --k 3                  # offline: every eval case 3 times (~8 min); pass^k per case
uv run python -m evals.run --model real --k 3 --case E-R1-optout  # live: chosen cases on the models
uv run python -m evals.run --model stub --k 3 --gate outreach  # the cases an agent's record lists: exit 1 unless all pass^k
uv run python scripts/smoke_models.py --backups                # live: one tiny call per model
uv run python scripts/render.py                                # OFFER.md and RULES.md from the registry
uv run python scripts/check_evidence.py                        # every claim's file exists at a pushed commit
```

## Models

NVIDIA's free API: Nemotron 3 Ultra (`large`) and Laguna XS 2.1 (`small`). Backups when Ultra stops answering:
Nemotron 3.5 Super, the free Ultra and Super on OpenRouter, Kimi K3.1 Pro, and last, only when every free one has
stopped answering, Ultra on OpenRouter's paid route.
On 2026-12-21 Ultra was down on NVIDIA and on OpenRouter's free route ("DEGRADED function cannot be invoked") and
the `large` route was served by Super; Kimi did not answer within 180 s (`evidence/models/smoke-2026-12-21.txt`).

## Credit

From my Week 2 repository ([delivery-harness](https://github.com/kidus888/delivery-harness) at `e1e8859`), each file
saying what it took and what changed: `opagent/llm.py` (changed: no order store; a reported-down model goes to its
backup), `opagent/mcpx.py` (changed: requests may be signed, and a connection refused partway closes what it
opened), `opagent/webhooks.py`, `opagent/jsonx.py` (unchanged), `tests/stub_model.py` (the
server; the Halden Trail script removed), `scripts/set_secret.sh` (default variable name), `config/models.yaml` (the
model and backup choices). Libraries: the MCP Python SDK, Starlette, uvicorn, httpx2, PyYAML, jsonschema, pytest.
Specification: Standard Webhooks (standardwebhooks.com); `tests/test_reused.py::test_signature_check` uses the
specification's published example key and message, which is why secret scanners may flag that file.
