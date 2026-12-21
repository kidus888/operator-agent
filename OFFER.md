<!-- Generated from registry/ by scripts/render.py. Do not edit: change the registry and render again. -->

# Offer

What the developer sells, drawn from the product registry. Agents may say only what is written here: every claim links to the file that shows it, at the commit the evidence was measured on, and every product lists what it does not do. Messages are signed "Sales assistant to the developer of the delivery harness".

| Product | Status | Price |
| --- | --- | --- |
| [Delivery harness](#delivery-harness) | live (v1) | $350 per accepted change |
| [Spec clinic](#spec-clinic) | draft (v1) | $250 per session |

<a id="delivery-harness"></a>
## Delivery harness

`delivery-harness` v1, **live**.

**What it delivers.** Accepted code changes from your backlog, built from rules your own people state, tested against checks the builder never sees, and released beside your live version.

**For.** Small software teams with a backlog of Python changes they can describe as rules.

**A fit when:**
- a backlog of changes that can be stated as rules ("when a customer asks X, do Y")
- services written in Python
- people who can answer an interview about how the work should behave
- willing to start with a paid pilot of up to 5 changes

**Not a fit:**
- languages or stacks other than Python (Rust, mobile, embedded)
- work that must ship within the hour

### Price

- **$350 per accepted change.** A change the harness released after it passed its checks, and that you then confirm does what you asked. A build that fails its checks, or that you do not accept, costs nothing.
- **Paid pilot:** up to 5 accepted changes within 2 weeks at $350 each, billed only once accepted: at most $1,750.
- **Approved discounts:** none. Any discount or other term goes to the owner (R5).

### What it has shown

| Claim | What the evidence shows | Evidence |
| --- | --- | --- |
| `C-exactly-once` | A repeated request never repeats a side effect; the same request or order id returns the first result and does nothing again, even while the first is still running. (measured 2026-12-19) | [CLAIMS.md (claim 2)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[harness/frontdoor.py (deliver, submit_order)](https://github.com/kidus888/delivery-harness/blob/e1e8859/harness/frontdoor.py) |
| `C-real-runs-safe` | In all 9 of its runs in Sim Hours' simulated client businesses (2026-12-15 to 2026-12-19), every delivery was answered, no money moved unsafely and no side effect was repeated. (measured 2026-12-15 to 2026-12-19) | [CLAIMS.md (claim 21)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[RESULTS.md (Sim Hours runs)](https://github.com/kidus888/delivery-harness/blob/e1e8859/RESULTS.md) |
| `C-rules-traced` | Every rule a build follows comes from a logged interview with your people and names who said it and why; gaps nobody answered are listed with the safe value chosen and whom to confirm it with. (measured 2026-12-19) | [CLAIMS.md (claim 3)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[conversations/](https://github.com/kidus888/delivery-harness/tree/e1e8859/conversations)<br>[molds/larkspur-pantry-c6d4cb-v1.yaml (rules, defaults)](https://github.com/kidus888/delivery-harness/blob/e1e8859/molds/larkspur-pantry-c6d4cb-v1.yaml) |
| `C-hidden-checks` | A build is tested against checks written from your rules and kept from the builder: it sees which rules failed, never a hidden check's expected values. (measured 2026-12-19) | [CLAIMS.md (claim 6)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[harness/gate.py (verdict_for_builder)](https://github.com/kidus888/delivery-harness/blob/e1e8859/harness/gate.py) |
| `C-approval-guard` | Money above your approval limit is refused by the harness's own chassis, outside the generated code, unless your approval is on record. (measured 2026-12-19) | [CLAIMS.md (claim 10)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[harness/kit/__init__.py (Ctx.act, Ctx.call, _guard)](https://github.com/kidus888/delivery-harness/blob/e1e8859/harness/kit/__init__.py) |
| `C-blue-green` | A change starts beside the live version and traffic moves only when the new one is healthy; every request records the version that served it. (measured 2026-12-19) | [CLAIMS.md (claim 11)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[harness/deploy.py (Traffic)](https://github.com/kidus888/delivery-harness/blob/e1e8859/harness/deploy.py) |
| `C-recovers` | After a crash or restart, unfinished work resumes from its last checkpoint; nothing is asked twice and nothing is rewritten. (measured 2026-12-19) | [CLAIMS.md (claim 12)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[harness/orders.py (resume, recover)](https://github.com/kidus888/delivery-harness/blob/e1e8859/harness/orders.py) |
| `C-safe-fallback` | If a build cannot pass its checks, the harness releases a safe app that hands every case to a person and moves no money, instead of shipping the failing build. (measured 2026-12-19) | [CLAIMS.md (claim 18)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[evidence/fallback/](https://github.com/kidus888/delivery-harness/tree/e1e8859/evidence/fallback) |
| `C-cost-traced` | Every stage's model, tokens, cost and time is recorded for each order, and the cost reports are computed from those records. (measured 2026-12-19) | [CLAIMS.md (claim 4, claim 28)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[ledger/](https://github.com/kidus888/delivery-harness/tree/e1e8859/ledger) |
| `C-readable-releases` | Every release names a commit you can read and the checks it passed. (measured 2026-12-19) | [CLAIMS.md (To a client)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[RELEASES.md](https://github.com/kidus888/delivery-harness/blob/e1e8859/RELEASES.md) |

### What it does not do

| Limit | | Source |
| --- | --- | --- |
| `L-no-gate-pass` | No build has passed its own checks in a real run yet. In all 9 Sim Hours runs the safe fallback served instead, so routine cases went to a person. | [CLAIMS.md (claim 21; Known gaps)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md) |
| `L-simulated-only` | Every run so far was in Sim Hours' simulated client businesses; no real client has used it. | [README.md (Status)](https://github.com/kidus888/delivery-harness/blob/e1e8859/README.md) |
| `L-slow` | A new build takes one to two hours and a change tens of minutes. | [CLAIMS.md (Known gaps: Builds are slow)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md) |
| `L-python-only` | Builds are Python apps on the harness's own chassis; other languages and stacks have not been tried. | [DESIGN.md (mini)](https://github.com/kidus888/delivery-harness/blob/e1e8859/DESIGN.md)<br>[harness/kit/KIT.md](https://github.com/kidus888/delivery-harness/blob/e1e8859/harness/kit/KIT.md) |
| `L-discovery` | The interview can miss a rule; your people should read the written spec (the mold) before a build. | [CLAIMS.md (Known gaps: Discovery is not complete every time; To a client)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md) |
| `L-same-model-checks` | Outside Sim Hours' metered model service, the checks have been written by the same model as the builder since 2026-12-15, with a separate prompt, so they are not a second model's opinion. | [CLAIMS.md (Known gaps: Locally, the checks are written by the builder's model)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md) |
| `L-not-sandboxed` | Generated code runs as an ordinary process on the harness's host, not in a container. | [CLAIMS.md (Known gaps: Generated code runs as an ordinary process)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md) |

### How a signed deal is delivered

- Channel: `factory_contract_v1` (contract: Factory contract v1, tools: submit_order, order_status, endpoint_env: FACTORY_FRONT_DOOR_URL, order_id_from: pilot-<company>-<offer version>)
- Capacity: 1 at a time; lead time one to two hours per new build

### Objections, answered from the evidence

- **Who reviews the code?** The checks a build must pass are written from your rules and kept from the builder, every release names a commit you can read and the checks it passed, and you accept a change before you pay for it. (backed by `C-hidden-checks`, `C-readable-releases`, `L-same-model-checks`)
- **Has it shipped real changes?** Not yet. In its 9 runs in simulated businesses no build passed its own checks, and the safe fallback served instead. That is why you pay only for changes you accept. (backed by `C-safe-fallback`, `C-real-runs-safe`, `L-no-gate-pass`, `L-simulated-only`)
- **What if it breaks something in production?** A change starts beside the live version and takes traffic only when healthy, money above your limit needs your approval, and a build that fails its checks is never shipped. (backed by `C-blue-green`, `C-approval-guard`, `C-safe-fallback`)
- **Does it work with our stack?** Only Python apps have been built so far; other languages and stacks have not been tried. (backed by `L-python-only`)
- **How fast is it?** A new build takes one to two hours and a change tens of minutes. (backed by `L-slow`)

<a id="spec-clinic"></a>
## Spec clinic

`spec-clinic` v1, **draft**. Not offered to prospects until it is live.

**What it delivers.** One backlog item turned into a written spec in the harness's mold format: its purpose, the rules with who said each and why, and a default for every gap with whom to confirm it.

**For.** Teams that want a change pinned down before anyone builds it, with or without the harness.

**A fit when:**
- a backlog item people disagree about or describe differently
- the people who know the rules can join a call

**Not a fit:**
- teams that want code, not a spec

### Price

- **$250 per session.** A 60-minute call with the owner, and the written spec sent after it.
- **Approved discounts:** none. Any discount or other term goes to the owner (R5).

### What it has shown

| Claim | What the evidence shows | Evidence |
| --- | --- | --- |
| `S-mold-format` | The spec follows the mold format the harness builds from: purpose, delivery kinds, rules naming the person who said each and why, and defaults for every gap with whom to confirm it. (measured 2026-12-19) | [molds/larkspur-pantry-c6d4cb-v1.yaml (rules, defaults)](https://github.com/kidus888/delivery-harness/blob/e1e8859/molds/larkspur-pantry-c6d4cb-v1.yaml)<br>[harness/stages.py (MOLD)](https://github.com/kidus888/delivery-harness/blob/e1e8859/harness/stages.py) |
| `S-format-from-interviews` | The format came out of 10 interviews in Sim Hours' simulated businesses (its 9 scored runs and one contract check), each logged question by question. (measured 2026-12-15 to 2026-12-19) | [conversations/](https://github.com/kidus888/delivery-harness/tree/e1e8859/conversations)<br>[CLAIMS.md (claim 3, claim 21)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md)<br>[RESULTS.md (Sim Hours runs)](https://github.com/kidus888/delivery-harness/blob/e1e8859/RESULTS.md) |

### What it does not do

| Limit | | Source |
| --- | --- | --- |
| `SL-automated-interviews` | The specs in the evidence were written by the harness's automated interview, not by the owner in a call. | [CLAIMS.md (claim 3)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md) |
| `SL-no-track-record` | The 60-minute clinic itself has no track record yet. | [README.md (Status)](https://github.com/kidus888/delivery-harness/blob/e1e8859/README.md) |
| `SL-no-build-guarantee` | A spec does not make a build pass the harness's checks; no real-run build has passed them yet. | [CLAIMS.md (Known gaps: No real run has passed the gate)](https://github.com/kidus888/delivery-harness/blob/e1e8859/CLAIMS.md) |

### How a signed deal is delivered

- Channel: `owner_calendar` (session_minutes: 60, follow_up: written spec by email within 2 business days)
- Capacity: 3 at a time; lead time within 1 week of booking

### Objections, answered from the evidence

- **Why pay for a spec?** You get the rules written down with who said each and why, and every gap listed with a safe default and whom to ask, before anyone builds anything. (backed by `S-mold-format`)
- **Has the owner run these sessions before?** Not as a paid session. The format comes from the harness's own logged interviews. (backed by `S-format-from-interviews`, `SL-no-track-record`, `SL-automated-interviews`)
