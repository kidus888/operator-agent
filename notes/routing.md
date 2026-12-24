# Routing: which model writes, and whether it thinks first

Agent records name a route in `model.route`; `config/models.yaml` says which model serves each route, what it falls
back to, and whether it thinks before answering.

| Route | Model (backups) | Thinking | Used for |
| --- | --- | --- | --- |
| `large` | Nemotron 3 Ultra (Super, Ultra on OpenRouter, Super on OpenRouter, Kimi; last, Ultra on OpenRouter's paid route) | on | Messages to prospects; the lead's plan and report |
| `large_fast` | the same | off | Only an answer with a short deadline, if the operator contract has one |
| `small` | Laguna XS 2.1 | (no switch) | Reading replies (intent, injection), the market's personas, fact gating |

The route's thinking switch reaches every backup, each in its own spelling (`chat_template_kwargs.enable_thinking` on
NVIDIA, `reasoning.enabled` on OpenRouter). Before this change it reached only the route's own model, so while Ultra
was down its backup Super would have answered with thinking off.

## The measurement: thinking on or off for first messages (2026-12-21)

The plan defaulted to thinking off for short sales messages, unmeasured. `scripts/measure_thinking.py` drafted a
first message to each of 10 invented prospects with thinking off and on, then thinking off again with one
regeneration that lists the checks the draft failed, which is what the pipeline will do. The prompt and checks are
the same in every mode, and each model was called directly with no backups.

**Ultra was down all day** (NVIDIA answered "DEGRADED function cannot be invoked"), so the large route's model in
practice, **Nemotron 3.5 Super**, was measured. Rerun on Ultra when it answers:
`uv run python scripts/measure_thinking.py` (and `--retry`).

Each draft was checked in code for:
- valid JSON;
- at most 120 words;
- exactly one question;
- the signature;
- no price;
- only known claim ids cited;
- no claim id in the body;
- no overclaiming words;
- the team's own need named.

| Mode | Drafts | All checks pass | Median s | Max s | Median tokens out | Failed checks |
| --- | --- | --- | --- | --- | --- | --- |
| thinking off | 10 | 5 | 4.8 | 6.1 | 186 | names_need x3, no_ids_in_body x1, words_le_120 x4 |
| thinking off + 1 regeneration | 10 | 7 | 6.1 | 28.8 | 255 | names_need x2, words_le_120 x3 |
| thinking on | 10 | 8 | 41.5 | 85.9 | 2149 | no answer x2 (all 4000 tokens spent thinking) |

Every draft is in [evidence/models/thinking-super-2026-12-21.jsonl](../evidence/models/thinking-super-2026-12-21.jsonl)
and [evidence/models/thinking-super-retry-2026-12-21.jsonl](../evidence/models/thinking-super-retry-2026-12-21.jsonl).

**Reading the drafts says more than the checks.**
- Thinking off, the model pastes claim text almost word for word ("it sees which rules failed, never a hidden check's
  expected values"). It also mixes up who is writing ("I am writing to the developer of a delivery harness"), and once
  it wrote "I know you keep postponing discount rules", which reads as surveillance.
- One draft that passed every check before the id check existed ended its body with "Claims used: C-rules-traced,
  C-hidden-checks, C-blue-green", so the prospect would have seen internal ids.
- A regeneration fixed what it was told about (length, the signature, naming the need) but kept the pasted claims.
- Thinking on, the drafts are shorter and written to the team: "Tomas, Brasswick Freight's monthly carrier-rate rules
  keep stacking up in the backlog. ..." (72 words).

**Cost** at listed prices (NVIDIA's free API charges nothing; R12's caps count these prices):

| Mode | Per draft, Super ($3 / $15 per M) | Per draft, Ultra ($0.30 / $1.20 per M) |
| --- | --- | --- |
| thinking off | $0.0052 | $0.0005 |
| thinking off + 1 regeneration | $0.0062 | $0.0005 |
| thinking on | $0.0346 | $0.0028 |

## Decision

- **`large` thinks.** It gives better drafts, and 8 of 10 passed every check against 7 of 10 with a regeneration.
  It costs about 7 times the time and 11 times the tokens. In a discrete-event sales week the clock waits for the model
  anyway, so 40 seconds per draft only costs wall time: 60 drafts take about 40 minutes.
- **Allow 8000 tokens a step** on `large` (`max_tokens_step` in the agent records, T8). At 4000, 2 of 10 drafts spent
  everything on thinking and said nothing. `Models.chat` doubles the allowance and asks again after an empty answer,
  but each such retry costs a minute.
- **The code checks every draft anyway** (T5: claims, price, address, length, signature, no internal ids). A draft
  that fails gets one regeneration naming what failed, and then goes to the owner. Thinking is not trusted in place of
  these checks.
- **`large_fast` exists for deadlines.** If the operator contract wants an answer within seconds, a 40-second draft
  would miss it; there thinking is off and the checks and regeneration do more of the work.
- **Spend caps at Super's price:** a worst-case reservation for an 8000-token step is about $0.12, and a draft costs
  about $0.035. An agent with a $0.50 daily cap writes about 12 drafts a day while Ultra is down, and about 170 on
  Ultra. Set the caps in T8 with this in mind.

## What this does not show

- Only 10 prospects and one prompt, written before the outreach agent's real prompt (T8).
- Super, not Ultra.
- The checks are shallow: a draft can pass them and still read badly, as shown above. The reading above is the
  assistant's own, not a blind rating.
