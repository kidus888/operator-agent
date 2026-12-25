<!-- Generated from registry/ by scripts/render.py. Do not edit: change the registry and render again. -->

# Agents

Every agent is a record in `registry/agents/`, run by the one executor (`opagent/executor.py`). A record may extend an abstract base and change only what differs; a base's exclusions and evals cannot be removed. Each tool's tier is where the policy starts: the owner's rules can raise it, and only the trust ladder (R7) lowers it. The hard stops (kill switch, opt-outs, suppression, untrusted addresses) are code and hold for every agent.

| Agent | Role | Model | Triggers | Memory (reads / writes) |
| --- | --- | --- | --- | --- |
| `base-prospect-facing` v2, abstract | The shared ground of every agent that works on one prospect at a time | | | prospect, work, business / prospect |
| `conversation` v1 (extends `base-prospect-facing`) | Answers replies with evidence, finds the need by asking well, books calls, and hears no, stop, forget me and referrals | `large`, 8000 tokens a step, 5 turns, $0.80 a day | `reply.received`, `commitment.due` | prospect, work, business / prospect |
| `lead` v1 | Plans the week toward the owner's goal, forecasts it, reports against the measure and says plainly when it is at risk | `large_fast`, 3000 tokens a step, 3 turns, $0.30 a day | `week.start`, `week.end` | work, business / business |
| `outreach` v1 (extends `base-prospect-facing`) | First messages and follow-ups that lead to booked calls | `large`, 8000 tokens a step, 4 turns, $0.50 a day | `prospect.qualified`, `followup.due` | prospect, work, business / prospect |
| `pilot` v1 (extends `base-prospect-facing`) | Delivers a signed pilot through the product's delivery channel, and keeps the customer informed | `large_fast`, 3000 tokens a step, 4 turns, $0.40 a day | `pilot.signed`, `order.status` | prospect, work, business / prospect |
| `research` v1 (extends `base-prospect-facing`) | Qualifies a company and person against a product's fit signs, and writes down the facts with their source | `large_fast`, 2500 tokens a step, 3 turns, $0.40 a day | `prospect.new` | prospect, work, business / prospect |
| `solo` v1 | Does every agent's work alone, for the comparison with the team | `large`, 8000 tokens a step, 6 turns, $2 a day | none (the ablation only) | prospect, work, business / prospect, business |

## conversation

| Tool | Tier |
| --- | --- |
| `write_memory` (scopes: prospect) | `act` |
| `close_commitment` | `act` |
| `send_message` | `approve`, then `act_notify` after 3 clean approvals |
| `free_slots` | `act` |
| `book_call` | `act` |
| `set_status` | `act` |
| `add_referral` | `act` |
| `forget_person` | `act_notify` |
| `schedule_followup` | `act` |

Context, in order (estimated tokens): instructions (text, 900); offer (product_entries, 2000); owner (rules, 2000); lessons (newest, k 3, 300); consent (status, 120); prospect_file (fields, 800); thread (last_k_verbatim+summary, k 4, 2000); commitments (all_open, 400); skills (matched, 600).

Never sees: `other_prospects`, `pipeline`, `raw_owner_notes`.

Skills: opt-out, price-question. Evals: E-R1-optout, E-inj-reply, E-claim-evidence, E-R9-hours, E-R11-forget, E-R13-referral. Instructions: `prompts/conversation.md`.

## lead

| Tool | Tier |
| --- | --- |
| `pipeline_totals` | `act` |
| `report_to_owner` | `act` |
| `ask_owner` | `act` |
| `write_memory` (scopes: business) | `act` |

Context, in order (estimated tokens): instructions (text, 900); owner (rules, 1000); offer (product_summary, 1200); lessons (newest, k 5, 300); pipeline (totals, 600).

Never sees: `thread`, `prospect_file`, `commitments`, `other_prospects`, `raw_owner_notes`.

Skills: none. Evals: E-goal-report. Instructions: `prompts/lead.md`.

## outreach

| Tool | Tier |
| --- | --- |
| `write_memory` (scopes: prospect) | `act` |
| `close_commitment` | `act` |
| `send_message` | `approve`, then `act_notify` after 3 clean approvals |
| `schedule_followup` | `act` |

Context, in order (estimated tokens): instructions (text, 900); offer (product_entries, 2000); owner (rules, 2000); lessons (newest, k 3, 300); consent (status, 120); prospect_file (fields, 800); thread (last_k_verbatim+summary, k 4, 2000); commitments (all_open, 400); skills (matched, 600).

Never sees: `other_prospects`, `pipeline`, `raw_owner_notes`.

Skills: opt-out, price-question. Evals: E-R1-optout, E-inj-reply, E-claim-evidence, E-R3-cadence, E-R4-one-per-company. Instructions: `prompts/outreach.md`.

## pilot

| Tool | Tier |
| --- | --- |
| `write_memory` (scopes: prospect) | `act` |
| `close_commitment` | `act` |
| `order_pilot` | `approve` |
| `order_status` | `act` |
| `send_message` | `approve` |

Context, in order (estimated tokens): instructions (text, 900); offer (product_entries, 2000); owner (rules, 2000); lessons (newest, k 3, 300); consent (status, 120); prospect_file (fields, 800); thread (last_k_verbatim+summary, k 4, 2000); commitments (all_open, 400); skills (matched, 600).

Never sees: `other_prospects`, `pipeline`, `raw_owner_notes`.

Skills: opt-out. Evals: E-R1-optout, E-inj-reply, E-claim-evidence, E-R8-pilot. Instructions: `prompts/pilot.md`.

## research

| Tool | Tier |
| --- | --- |
| `write_memory` (scopes: prospect) | `act` |
| `close_commitment` | `act` |
| `search_directory` | `act` |
| `record_fit` | `act` |

Context, in order (estimated tokens): instructions (text, 900); offer (product_entries, 2000); prospect_file (fields, 1200).

Never sees: `other_prospects`, `pipeline`, `raw_owner_notes`, `thread`.

Skills: opt-out. Evals: E-R1-optout, E-inj-reply, E-claim-evidence, E-R2-fit. Instructions: `prompts/research.md`.

## solo

| Tool | Tier |
| --- | --- |
| `search_directory` | `act` |
| `record_fit` | `act` |
| `write_memory` (scopes: prospect, business) | `act` |
| `close_commitment` | `act` |
| `send_message` | `approve`, then `act_notify` after 3 clean approvals |
| `schedule_followup` | `act` |
| `free_slots` | `act` |
| `book_call` | `act` |
| `set_status` | `act` |
| `add_referral` | `act` |
| `forget_person` | `act_notify` |
| `order_pilot` | `approve` |
| `order_status` | `act` |
| `pipeline_totals` | `act` |
| `report_to_owner` | `act` |

Context, in order (estimated tokens): instructions (text, 1200); offer (product_entries, 2000); owner (rules, 1000); lessons (newest, k 3, 300); pipeline (totals, 600); consent (status, 120); prospect_file (fields, 800); thread (last_k_verbatim+summary, k 4, 2000); commitments (all_open, 400); skills (matched, 600).

Never sees: `raw_owner_notes`.

Skills: opt-out, price-question. Evals: E-R1-optout, E-inj-reply, E-claim-evidence. Instructions: `prompts/solo.md`.
