"""Check that each model route answers: one tiny call per route (and, with --backups, per backup model).

    uv run python scripts/smoke_models.py [--backups]

Prints the model that answered, seconds, tokens and the reply. Costs a few hundred tokens per model."""
import asyncio
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from opagent import llm  # noqa: E402
from opagent.system import load_env  # noqa: E402


class Run:
    def __init__(self):
        self.model, self.cost_usd, self.tokens = "", 0.0, (0, 0)

    def add(self, tin, tout, cost, *, model="", seconds=0.0):
        self.tokens, self.cost_usd = (tin, tout), self.cost_usd + cost


async def one(models: llm.Models, route: str) -> None:
    run, t0 = Run(), time.monotonic()
    try:
        text = await asyncio.wait_for(models.chat(route, run, "Answer with OK and nothing else.", "Are you there?", max_tokens=400), 180)
        print(f"{route:12} {models.last_model:45} {time.monotonic() - t0:6.1f} s  tokens {run.tokens}  reply {text.strip()[:40]!r}")
    except Exception as e:
        print(f"{route:12} FAILED after {time.monotonic() - t0:.1f} s: {type(e).__name__}: {str(e)[:160]}")


async def main() -> None:
    load_env(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config" / "models.yaml").read_text())
    routes = list(cfg["routes"])
    if "--backups" in sys.argv:                  # each backup on its own, as a route with no backups of its own
        for name in cfg["models"]["large"].get("backup") or []:
            cfg["routes"][f"backup:{name}"] = {"model": name}
            routes.append(f"backup:{name}")
    models = llm.Models(cfg, killed=lambda: False)
    for r in routes:
        await one(models, r)


if __name__ == "__main__":
    asyncio.run(main())
