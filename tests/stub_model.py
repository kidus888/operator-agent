"""An OpenAI-compatible model that answers from a script, so the whole system can run offline in tests.

The server is Week 2's (delivery-harness@e1e8859, tests/stub_model.py); its Halden Trail script is gone. Scripts are
registered by system-prompt prefix with `@script("You are the outreach agent")`; T8 and T10 add them for the agents
and the market's personas. An unscripted prompt gets "{}".

Run: `uv run python tests/stub_model.py 9200`, then point the `stub` provider at it
(`STUB_MODEL_URL=http://127.0.0.1:9200/v1`, `STUB_MODEL_KEY=stub`)."""
import json
import sys
from pathlib import Path
from typing import Callable

import uvicorn
import yaml
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

SCRIPTS: list[tuple[str, Callable[[str, str], str]]] = []


def script(prefix: str):
    """Answer every call whose system prompt starts with `prefix`; the function gets (system, user) and returns text."""
    def register(fn):
        SCRIPTS.append((prefix, fn))
        return fn
    return register


@script("Answer with OK")
def ok(system: str, user: str) -> str:
    return "OK"


@script("Answer with JSON")
def echo_json(system: str, user: str) -> str:
    return json.dumps({"echo": user})


def answer(system: str, user: str) -> str:
    for prefix, fn in SCRIPTS:
        if system.startswith(prefix):
            return fn(system, user)
    return "{}"


async def chat(request):
    body = await request.json()
    msgs = body["messages"]
    text = answer(msgs[0]["content"], msgs[-1]["content"])
    return JSONResponse({"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": sum(len(m["content"]) for m in msgs) // 4, "completion_tokens": len(text) // 4}})


async def models(request):
    """The models this service offers (the ids config/models.yaml asks for), as an OpenAI-style list."""
    cfg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config" / "models.yaml").read_text())
    return JSONResponse({"object": "list", "data": [{"id": m["id"], "object": "model"} for m in cfg["models"].values()]})


app = Starlette(routes=[Route("/v1/chat/completions", chat, methods=["POST"]), Route("/v1/models", models, methods=["GET"])])
if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 9200, log_level="warning")
