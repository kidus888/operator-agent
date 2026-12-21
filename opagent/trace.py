"""The trace: one JSONL row per step, so every action can be explained afterwards from the files alone.

A step records what triggered it, which agent (at which version) ran, what entered its context (the manifest: each
section's source, version, size and hash, never the text itself), the model and its cost, what it proposed, the
policy tier and decision, what happened and why. RESULTS.md, AUTONOMY.md and the evals are built from these rows.

Every row is scrubbed before it is written: values under credential-like keys (`app_token`, `webhook_secret`,
`api_key`, `authorization`, ...) and strings that look like credentials (`nvapi-...`, `sk-or-...`, `whsec_...`,
`gho_...`, `Bearer ...`) become "(hidden)". Counters such as `tokens_in` and ids such as `idempotency_key` are kept."""
from __future__ import annotations

import json
import re
import secrets
import time
from pathlib import Path
from typing import Any

CREDENTIAL_KEY = re.compile(
    r"(^|[_-])(token|secret|password|passwd|authorization|bearer|api[_-]?key|relay[_-]?key|private[_-]?key|access[_-]?key)($|[_-])",
    re.IGNORECASE)
CREDENTIAL_VALUE = re.compile(
    r"(nvapi-[A-Za-z0-9_-]{8,}|sk-or-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{20,}|whsec_[A-Za-z0-9+/=]{8,}"
    r"|gh[opsur]_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._~+/=-]{8,})")
HIDDEN = "(hidden)"


def scrub(value: Any, key: str = "") -> Any:
    """`value` with credentials hidden, by key and by shape, at any depth."""
    if key and CREDENTIAL_KEY.search(key) and value not in (None, "", [], {}):
        return HIDDEN
    if isinstance(value, dict):
        return {k: scrub(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    if isinstance(value, str):
        return CREDENTIAL_VALUE.sub(HIDDEN, value)
    return value


class Tracer:
    def __init__(self, directory: str | Path, run_id: str, clock, *, file: str | None = None):
        """Rows go to `<directory>/<file>`, or `<directory>/<run_id>.jsonl`; many runs may share one file."""
        self.run_id, self.clock = run_id, clock
        self.path = Path(directory) / (file or f"{run_id}.jsonl")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def step(self, *, trigger: str, agent: str, outcome: str, reason: str = "", parent: str | None = None,
             subject: str | None = None, context_manifest: list[dict] | None = None, model: str | None = None,
             tokens_in: int = 0, tokens_out: int = 0, cost_usd: float = 0.0, proposed_action: dict | None = None,
             tier: str | None = None, decision: str | None = None, **extra: Any) -> str:
        """Write one step and return its id (pass it as `parent` to the steps it caused).

        `agent` is "id@version" (or a component such as "policy" or "scheduler"); `subject` is what the step is about,
        such as a prospect id; `outcome` is what happened (sent, refused, waiting_approval, skipped, error, ...)."""
        trace_id = f"tr-{int(time.time() * 1000):x}-{secrets.token_hex(3)}"
        row = {"trace_id": trace_id, "parent": parent, "run_id": self.run_id, "t_virtual": self.clock.iso(),
               "t_wall": round(time.time(), 3), "trigger": trigger, "agent": agent, "subject": subject,
               "context_manifest": context_manifest or [], "model": model, "tokens_in": int(tokens_in),
               "tokens_out": int(tokens_out), "cost_usd": round(float(cost_usd), 6), "proposed_action": proposed_action,
               "tier": tier, "decision": decision, "outcome": outcome, "reason": reason, **extra}
        line = json.dumps(scrub(row), ensure_ascii=False, default=str)
        with self.path.open("a", encoding="utf-8") as f:     # one write per row: a killed process leaves whole lines
            f.write(line + "\n")
            f.flush()
        return trace_id

    def rows(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]
