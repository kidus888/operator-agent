# operator-agent

TRP2 Week 3. A persistent, multi-agent operator system that sells the products its owner registers, starting with
the Week 2 delivery harness. It finds teams, writes to them, answers only what the evidence backs, follows up, books
calls, and hands signed pilots to the harness through Factory contract v1, over weeks of virtual time, under the
owner's rules.

Status (2026-12-21): T0, the repository setup. The plan is in
[`docs/superpowers/plans/2026-12-21-operator-agent.md`](docs/superpowers/plans/2026-12-21-operator-agent.md); the brief
is kept locally in `docs/spec/` (not committed).

## Layout so far

| Path | What it is |
| --- | --- |
| `opagent/llm.py` | Model calls: streamed, metered, a backup chain, a budget per scope, the kill switch (`$OPAGENT_WORK/KILL`) |
| `opagent/mcpx.py` | MCP tool server from a table, and a reconnecting tool client with whole-call time limits |
| `opagent/webhooks.py` | Standard Webhooks signature check on incoming calls (`Signed`); `redact()` for anything logged |
| `opagent/jsonx.py` | Reading JSON out of a model's answer |
| `config/models.yaml` | Which model serves each route (`large`, `small`) and its backups |
| `tests/stub_model.py` | A scripted OpenAI-compatible model, so everything runs offline in tests |
| `scripts/smoke_models.py` | One tiny call per route (and per backup with `--backups`) |
| `scripts/set_secret.sh` | Put a secret in `.env` without showing it |
| `evidence/` | Measurements behind decisions and claims |

## Run

```sh
uv sync
cp .env.example .env && scripts/set_secret.sh NVIDIA_API_KEY   # in your own terminal; keys are never shown
uv run pytest -q                                               # offline: the stub model, local test servers
uv run python scripts/smoke_models.py --backups                # live: one tiny call per model
```

## Models

NVIDIA's free API: Nemotron 3 Ultra (`large`) and Laguna XS 2.1 (`small`). Backups when Ultra stops answering:
Nemotron 3.5 Super, Ultra paid on OpenRouter, the free Ultra and Super on OpenRouter, then Kimi K3.1 Pro.
On 2026-12-21 Ultra was down on NVIDIA and on OpenRouter's free route ("DEGRADED function cannot be invoked") and
the `large` route was served by Super; Kimi did not answer within 180 s (`evidence/models/smoke-2026-12-21.txt`).

## Credit

From my Week 2 repository ([delivery-harness](https://github.com/kidus888/delivery-harness) at `e1e8859`), each file
saying what it took and what changed: `opagent/llm.py` (changed: no order store; a reported-down model goes to its
backup), `opagent/mcpx.py`, `opagent/webhooks.py`, `opagent/jsonx.py` (unchanged), `tests/stub_model.py` (the
server; the Halden Trail script removed), `scripts/set_secret.sh` (default variable name), `config/models.yaml` (the
model and backup choices). Libraries: the MCP Python SDK, Starlette, uvicorn, httpx2, PyYAML, jsonschema, pytest.
Specification: Standard Webhooks (standardwebhooks.com); `tests/test_reused.py::test_signature_check` uses the
specification's published example key and message, which is why secret scanners may flag that file.
