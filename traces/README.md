# Traces: every step of the submitted sales week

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
