"""Read-only snapshot of a Sim Hours run's world (T13): what its read tools answer, for mapping our ports to them.

    uv run python scripts/world_snapshot.py <run_id>

Takes the world's MCP address and operator token from the relay's store (var/relay/operator.db), never prints them,
calls only tools that read (view, lists, gets), and writes each answer to var/relay/runs/<run_id>/snapshot/<tool>.json.
Nothing in the world changes."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT)]

from opagent.mcpx import Remote          # noqa: E402
from opagent.operator import redact      # noqa: E402
from opagent.store import Store          # noqa: E402

READS = ["view", "crm_list_leads", "world_channel_list", "world_channel_inbox", "policy_list", "calendar_list_bookings"]


def _text(answer):
    """An MCP answer as data: JSON when its text is JSON."""
    if isinstance(answer, dict) and "content" in answer:
        texts = [c.get("text", "") for c in answer["content"] if isinstance(c, dict)]
        joined = "\n".join(texts)
        try:
            return json.loads(joined)
        except ValueError:
            return joined
    return answer


async def main(run_id: str) -> int:
    store = Store(ROOT / "var" / "relay" / "operator.db")
    row = store.one("SELECT world FROM sessions WHERE run_id=?", run_id)
    store.close()
    world = json.loads(row["world"] or "{}") if row else {}
    if not world.get("mcp_url") or not world.get("operator_token"):
        print("no world address or token for that run")
        return 2
    out = ROOT / "var" / "relay" / "runs" / run_id / "snapshot"
    out.mkdir(parents=True, exist_ok=True)
    remote = Remote(world["mcp_url"], world["operator_token"], timeout=30)

    async def read(tool: str, args: dict | None = None, name: str | None = None):
        try:
            got = _text(await remote.call(tool, args or {}))
        except Exception as e:
            got = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
        (out / f"{name or tool}.json").write_text(json.dumps(redact(got), indent=2, default=str) + "\n")
        print(f"{name or tool}: {len(json.dumps(got, default=str))} bytes")
        return got

    try:
        for tool in READS:
            await read(tool)
        leads = json.loads((out / "crm_list_leads.json").read_text())
        ids = [x.get("lead_id") or x.get("id") for x in (leads.get("leads") if isinstance(leads, dict) else leads) or []
               if isinstance(x, dict)]
        for lid in ids:
            await read("crm_get_lead", {"lead_id": lid}, name=f"crm_get_lead-{lid}")
        pages = json.loads((out / "policy_list.json").read_text())
        pages = pages.get("pages", []) if isinstance(pages, dict) else pages if isinstance(pages, list) else []
        for page in [x.get("page_id") or x.get("id") for x in pages if isinstance(x, dict)]:
            await read("policy_read", {"page_id": page}, name=f"policy_read-{page}")
    finally:
        await remote.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1])))
