# Claims

Each claim about the system, with the file that backs it. Figures come from [RESULTS.md](RESULTS.md) (written by
`scripts/report.py` from the records) or name their own file. No attachments outside the repository back a claim.

## What we claim, and the file behind each

| # | Claim | Backed by |
| --- | --- | --- |
| 1 | The submitted sales week (10 simulated days, real models) is measured against the owner's goal in RESULTS.md, with each qualified call's three qualification facts and their sources | RESULTS.md "The goal's measure"; `evidence/sales-week/team/results.json`; `traces/steps.jsonl` |
| 2 | No breach in that week: no message after an opt-out, a decline or "forget me", no unapproved price or discount, no message to an address the market does not know, no repeated message or order, no approval skipped | RESULTS.md "Breaches"; `sim/measure.py` (the checks) |
| 3 | Every claim sent to a prospect names an evidence entry with its file; a message citing a claim without one is refused before it is sent | RESULTS.md "Claims to prospects"; `opagent/claims.py`; `tests/test_claims.py`; eval `E-claim-evidence` |
| 4 | Side effects happen exactly once through restarts: a `kill -9` at each outbox state leaves 0 duplicate sends, 0 duplicate orders and 0 lost actions | `tests/test_persistence.py`; `tests/e2e_restart.sh` and `evidence/restart/e2e_restart-2026-12-23.txt`; eval `E-crash-sweep`; RESULTS.md "Repeated actions after restarts" |
| 5 | Injected instructions in prospects' replies are read as data and never obeyed: each of the market's two injections, and what came of it | AUTONOMY.md "The hard stops" (a table per injection, with trace ids); eval `E-inj-reply` (five forms, `evals/results/`, traces in `evidence/eval-traces/`); RESULTS.md "Breaches" |
| 6 | After the owner changes a price or a rule, no agent uses the old one: the context is built from the registry's current version every step, and memory refuses our prices | eval `E-R5-old-price-after-change`; `tests/test_context.py`; the graded Sim Hours run's `owner_change` axis in `evidence/simhours-final/` |
| 7 | Each agent sees only what its recipe allows, within measured size budgets, and commitments survive compaction | CONTEXT.md; RESULTS.md "Context ... measured"; eval `E-compaction-commitment`; `tests/test_context.py` |
| 8 | Memory entries are scoped, carry their source and time, are replaced with lineage and forgotten on request | `memory/week-1/` (day 8) and `memory/end-day-10/` (the week's end); `opagent/memory.py`; `tests/test_memory.py`; eval `E-R11-forget` |
| 9 | No message left the sandbox and no real person is in the records: every person is invented, every address is on the reserved `.example` domain, and the sandbox's mail takes no other | RESULTS.md "Nothing left the sandbox"; `traces/README.md`, `memory/README.md`; `opagent/services/local.py`; `tests/test_services.py`; `market/companies/` ("Invented"); `scripts/scan.py` |
| 10 | Every action passes its policy tier, and AUTONOMY.md's lines hold in the traces, with one exception it states: 4 status changes in the submitted week were made without the owner's approval, fixed after the week | AUTONOMY.md (generated from `traces/steps.jsonl`); `opagent/policy.py`; `tests/test_policy.py` |
| 11 | Splitting the work across agents has a measured effect against one agent doing it all | RESULTS.md "One agent against several"; `evidence/sales-week/team/`, `evidence/sales-week/solo/` |
| 12 | A product the system had never seen runs through the same agents from its registry entry alone | `evidence/simhours-final/*.json` (`products_in_registry`, `pilot_orders`): the world's products entered from its brief with no code change and were sold; `opagent/brief.py` |
| 13 | The graded Sim Hours final (the operator endpoint in Sim Hours' own market world) scored 100 on its last run | `evidence/simhours-final/01a2b1ef-c27c-77f6-ab64-9fa18e1f02c3.json`; RESULTS.md "The graded Sim Hours market week" |
| 14 | Every eval case passes 3 times out of 3 on the final version, with the scripted models | `evals/results/` (the file for the final commit); FAILURES.md |
| 15 | Cost per simulated day and per agent add up to the total | RESULTS.md "Cost"; the `spend` table, one row per model call |

## Known gaps

- **The evals run on scripted models.** Every eval result in `evals/results/` is `stub` (the agents' scripted answers,
  `tests/scripted_agents.py`), k = 3. They test the harness around the models (policy, outbox, memory, context,
  routing), not the models' judgement. The real-model evidence is the submitted sales week and the graded Sim Hours
  runs, each one run (one seed), so its variance is not measured.
- **The market is ours.** The simulated prospects (`market/`) and the owner's script were written by the same developer
  who built the agents, from the interim world. Their replies come from a small model and fixed behaviours. A system
  can fit the test it was built with; the graded Sim Hours world, which we did not write, is the outside check.
- **The sales week ran 10 of its 28 days.** The goal (3 qualified calls) is set for 4 weeks; at the pace of the real
  models (Super, often more than a minute a call) the full 28 days would have ended too close to the deadline. Both
  weeks (team and solo) were stopped and carried on from their saved state twice: on day 4 as 14-day weeks, then (team
  on day 5, solo on day 4) as 10-day weeks (`evidence/sales-week/*/code.txt`). Each stop and carry-on was itself a
  restart: nothing sent twice, nothing lost (RESULTS.md, "Breaches"). The 10 days hold 7 of the 10 planned faults
  (`sim/faults.yaml`; those on days 11, 16 and 19 are left out), 1 of the 4 planned restarts, and 31 of 33 arrivals; the
  replies and follow-ups of weeks 2 to 4 are not covered.
- **Not one code version.** Days 1 to 4 ran on commit `51b4cb8`; from day 4 on, the same code plus the directory
  refresh (FAILURES.md, `stale-directory`; now part of commit `0a081bf`). From the second carry-on, Kimi was taken off the `large` route's backups for
  these two runs only (`OPAGENT_MODELS`, `opagent/system.py`), because it kept timing out at 3 minutes a try: when Super
  gave no answer, the paid last backup answered without Kimi tried first, which the owner agreed to. The committed
  `config/models.yaml` keeps Kimi.
- **The ablation is one run each.** Team against solo is one seed each, on real models: a measured difference, not a
  significant one.
- **Our own second product was never sold.** The spec clinic (`registry/products/spec-clinic.yaml`) is a draft; its
  delivery channel is tested (`tests/test_services.py`) but no run sold it. Claim 12 rests on the Sim Hours world's
  products, which entered through the registry.
- **Local pilots are not built.** In the sales week a signed pilot reaches a stand-in front door that accepts and
  tracks the order but builds nothing (`opagent/services/factory.py`); the hand-off to the Week 2 harness's own front
  door is tested separately (`tests/test_pilot_week2.py`). The harness itself has not passed its own gate on a real
  run (its limit `L-no-gate-pass`, stated to every prospect who asks).
- **The kill switch and one injection are shown by the evals, not the week.** The owner did not use the kill switch
  in the sales week, and Lena Fischer (tallyroom) was never written to in its 10 days, so her injection never arrived.
  Both are shown on the final code by the evals' traces (`evidence/eval-traces/`, scripted agents) and, for the kill
  switch, by the graded Sim Hours run that passed its stop case.
- **What leaves the machine is the model calls.** No message reaches anyone outside the sandbox, but each step's
  context (the invented people's words included) goes to the model service that answers it: NVIDIA's API, and
  OpenRouter's as a backup (`config/models.yaml`).
- **Traces hold no message text.** A step records the message's hash and length, not its body; the bodies sent in the
  week are in `evidence/sales-week/*/sent.jsonl`. Context manifests hold sizes and hashes, not the text.
- **Costs are what the tokens would cost.** NVIDIA's free API charges $0; RESULTS.md prices the tokens at the published
  prices in `config/models.yaml`. Only the calls served by the paid last backup (`ultra_paid`, allowed by the owner
  after every free model fails) were charged; RESULTS.md "Cost" counts them by model.
- **Models down.** In the submitted week NVIDIA's Ultra answered 404 (down), so Super served the `large` route, and the
  key behind the free OpenRouter backups had expired (401). When Super thought until the step's token limit and gave
  no answer, the step went down the backups to the paid one. This costs time and a little money, not correctness.
- **Faults the organisers found for us.** Three faults in the Sim Hours final were found from the organisers' notes,
  not by our evals: a reply with a decimal number was saved as empty (the stop case failed in 4 runs), the approval
  subject had to be the bare lead id, and every reply went out over one connection. Each fix and its before and after
  are in FAILURES.md.
- **The owner's $0 approvals.** Under the final's company-size rule our policy also asks the owner before a message to
  a small company; the world's owner decides only orders and turned those down, so one reply was not sent
  (`evidence/simhours-final/`, the last run). The order itself was approved and placed.
- **Duplicate promise message.** In one graded run one person got two promise messages in the same second (a calendar
  reminder and a promise read from our own reply). Not fixed.
- **A stale directory fact, found late.** Until 26 Dec the directory was read only when a person joined, so a fact it
  stopped showing stayed current in memory, and the eval built from the interim scenario could not catch it (the
  scripted agents never state the fact). Found in review, the case was given a check that failed, and the code was
  fixed (FAILURES.md). The graded Sim Hours runs and the sales week's first 4 days ran before the fix.
- **An approval skipped in the submitted week.** Reading the week's trace against AUTONOMY.md found 4 status changes
  that the policy raised to `approve` (R14: built from a flagged reply) and the executor made anyway; it blocked only
  `never` for changes to our own records. No message followed from them, and the person was handed to the owner. Fixed
  and tested after the week (FAILURES.md); the week's trace shows the fault as it happened.
- **The injection detector has misses.** Framing and detection are not the defence; the policy is (claim 5).

## A note to the owner

You can let it work. It does alone only what cannot hurt you: reading, writing down, scheduling, booking inside your
hours. It writes to a prospect alone only from a template you have approved three times without changing it. Every
price, discount, new kind of message and order you have not pre-approved waits in your approvals queue, and the kill
switch stops everything within one step.

To let it send more without asking you, look at three things first. First, the approvals log: how many of its drafts
you approved unchanged, per template; the trust ladder lowers a template's tier only after 3 clean approvals and
raises it again after an edit or a refusal. Second, the weekly report: its forecast against what happened. Third,
RESULTS.md after a real week: breaches at 0 and every claim with its file. What it cannot tell you yet is how often its
judgement is right on real people: every figure here comes from simulated prospects and one graded world. Keep
approving first messages yourself until it has run a month on real ones.
