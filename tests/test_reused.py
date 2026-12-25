"""Tests for the modules copied from Week 2 (delivery-harness@e1e8859).

The first three are Week 2's own tests (tests/test_harness.py), changed only for the new `Models` and `chat`
signatures. The rest are new: they cover what changed in the copy and check the copies work on this project's
dependencies (the MCP SDK round trip, the stub model over HTTP)."""
import asyncio
import base64
import time

import pytest

from opagent import llm
from opagent.jsonx import parse_json
from opagent.mcpx import Remote, Tool, ToolError, http_app, make_server, obj
from opagent.webhooks import Signed, redact, webhook_keys, webhook_signature


# --- Week 2's tests --------------------------------------------------------------------------------------------------

def test_signature_check():
    # the Standard Webhooks specification's own example
    key = webhook_keys("whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw")[0]
    assert webhook_signature(key, "msg_p5jXN8AQM9LWM0D4loKWxJek", "1614265330", b'{"test": 2432232314}') == \
        "g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
    secret = "whsec_" + base64.b64encode(b"k" * 32).decode()
    body, t = b'{"a":1}', str(int(time.time()))

    def headers(msg_id="msg_1", ts=t, b=body, sec=secret):
        sig = webhook_signature(webhook_keys(sec)[0], msg_id, ts, b)
        return {"webhook-id": msg_id, "webhook-timestamp": ts, "webhook-signature": f"v1,bm90IHRoaXM= v1,{sig}"}
    s = Signed(None, secret)
    assert s.valid(headers(), body)                                          # one of several signatures matches
    assert not s.valid(headers(), body + b" ")                               # body changed
    assert not s.valid(headers(sec="whsec_" + base64.b64encode(b"x" * 32).decode()), body)
    assert not s.valid(headers(ts=str(int(time.time()) - 301)), body)        # more than 5 minutes off
    assert not s.valid(headers(ts=str(int(time.time()) + 301)), body)
    assert not s.valid({k: v for k, v in headers().items() if k != "webhook-id"}, body)

    runs = []                                                                # a repeated webhook-id is not run again

    async def app(scope, receive, send):
        runs.append((await receive())["body"])
        status = 500 if b"fail" in runs[-1] else 200
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"answer %d" % len(runs)})

    async def post(gate, msg_id, b):
        h = headers(msg_id, str(int(time.time())), b)
        scope = {"type": "http", "method": "POST", "headers": [(k.encode(), v.encode()) for k, v in h.items()]}
        out = []

        async def receive():
            return {"type": "http.request", "body": b, "more_body": False}

        async def send(m):
            out.append(m)
        await gate(scope, receive, send)
        return out[0]["status"], out[-1]["body"]
    gate = Signed(app, secret)
    assert asyncio.run(post(gate, "msg_a", body)) == (200, b"answer 1")
    assert asyncio.run(post(gate, "msg_a", body)) == (200, b"answer 1")      # the first answer, not run again
    assert asyncio.run(post(gate, "msg_b", body)) == (200, b"answer 2")
    assert asyncio.run(post(gate, "msg_c", b"fail")) == (500, b"answer 3")
    assert asyncio.run(post(gate, "msg_c", b"fail")) == (500, b"answer 4")   # a failed first try is run again
    assert len(runs) == 4


def test_models_chosen_on_an_unknown_service():
    from opagent.llm import choose
    prefer = {"large": ["nemotron-3-ultra", "claude-sonnet", "gpt-5"], "examiner": ["mistral-large", "claude-opus", "claude-sonnet"],
              "small": ["laguna", "claude-haiku", "mini"]}
    offered = ["text-embed-3", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"]
    large = choose("large", "nvidia/nemotron-3-ultra-550b-a55b", offered, prefer)
    assert large == "claude-sonnet-5-5"
    assert choose("examiner", "mistralai/mistral-large-4-1t-a52b", offered, prefer, avoid=large, fallback=large) == "claude-opus-5-5"
    assert choose("small", "poolside/laguna-xs-2.1", offered, prefer, fallback=large) == "claude-haiku-5-5"
    offered = ["nvidia/nemotron-3-ultra-550b-a55b", "poolside/laguna-xs-2.1"]
    large = choose("large", "nvidia/nemotron-3-ultra-550b-a55b", offered, prefer)
    assert choose("examiner", "mistralai/mistral-large-4-1t-a52b", offered, prefer, avoid=large, fallback=large) == large
    assert choose("large", "x", ["whisper-large-v3", "some-chat-model"], {}) == "some-chat-model"


class Run:
    """What a call is metered into (Week 2: a ledger row)."""
    def __init__(self, model="big"):
        self.model, self.cost_usd, self.calls = model, 0.0, []

    def add(self, tin, tout, cost, *, model="", seconds=0.0):
        self.calls.append((tin, tout, cost))
        self.cost_usd += cost


def test_a_model_that_stops_answering_hands_its_calls_to_a_backup(monkeypatch):
    monkeypatch.setenv("NOPE", "k")
    cfg = {"providers": {"p": {"base_url": "http://x", "key_env": "NOPE"}},
           "models": {"large": {"provider": "p", "id": "big", "backup": ["b1", "b2"]}, "b1": {"provider": "p", "id": "spare"},
                      "b2": {"provider": "p", "id": "last"}},
           "routes": {"implement": {"model": "large", "params": {"reasoning_effort": "low"}}}}
    calls = []

    async def fake(m, system, user, max_tokens, temperature):
        calls.append((m["id"], dict(m["params"])))
        if m["id"] == "big":
            raise RuntimeError("model http 503: Service Unavailable")
        return "answer", {"prompt_tokens": 1, "completion_tokens": 1}, "stop"

    async def no_wait(_):
        return None

    monkeypatch.setattr(llm, "stream_chat", fake)
    monkeypatch.setattr(llm.asyncio, "sleep", no_wait)
    monkeypatch.setattr(llm, "_DOWN", {})
    models, run = llm.Models(cfg, killed=lambda: False), Run()
    assert asyncio.run(models.chat("implement", run, "s", "u")) == "answer"
    assert [c[0] for c in calls] == ["big", "big", "spare"]     # two misses, then the backup
    assert calls[2][1] == {}                                   # the route's settings are for its own model, not the backup's
    assert "backup spare" in run.model                         # the record names the model that answered
    calls.clear()
    asyncio.run(models.chat("implement", Run(), "s", "u"))
    assert [c[0] for c in calls] == ["spare"]                  # for a while, straight to the backup
    llm._DOWN["big"] = 0                                       # once that while is over, the model is tried again
    calls.clear()
    asyncio.run(models.chat("implement", Run(), "s", "u"))
    assert [c[0] for c in calls] == ["big", "big", "spare"]
    calls.clear()                                              # a backup that thinks until it runs out: the next backup

    async def thinks(m, system, user, max_tokens, temperature):
        calls.append((m["id"], max_tokens))
        if m["id"] == "big":
            raise RuntimeError("model http 503: Service Unavailable")
        return ("", {}, "length") if m["id"] == "spare" else ("answer", {}, "stop")

    monkeypatch.setattr(llm, "stream_chat", thinks)
    llm._DOWN.clear()
    assert asyncio.run(models.chat("implement", Run(), "s", "u", max_tokens=1000)) == "answer"
    assert [c[0] for c in calls] == ["big", "big", "spare", "last"]
    assert calls[3][1] == 1000                                 # not the doubled allowance meant for the same model


# --- new: what changed in the copy ------------------------------------------------------------------------------------

def _cfg():
    return {"providers": {"stub": {"base_url_env": "STUB_MODEL_URL", "key_env": "STUB_MODEL_KEY"}},
            "models": {"m": {"provider": "stub", "id": "stub-model", "in": 1.0, "out": 1.0}},
            "routes": {"r": {"model": "m"}}}


def test_the_kill_switch_stops_a_call_before_it_is_made(monkeypatch, tmp_path):
    monkeypatch.setenv("STUB_MODEL_KEY", "k")
    monkeypatch.setenv("STUB_MODEL_URL", "http://unused")

    async def never(*a):
        raise AssertionError("no model call may be made")
    monkeypatch.setattr(llm, "stream_chat", never)
    with pytest.raises(llm.Killed):
        asyncio.run(llm.Models(_cfg(), killed=lambda: True).chat("r", Run(), "s", "u"))
    with pytest.raises(llm.Killed, match="owner: stop"):
        asyncio.run(llm.Models(_cfg(), killed=lambda: "owner: stop").chat("r", Run(), "s", "u"))
    # the default kill switch is the file $OPAGENT_WORK/KILL
    monkeypatch.setenv("OPAGENT_WORK", str(tmp_path))
    models = llm.Models(_cfg())
    assert not models.killed()
    (tmp_path / "KILL").write_text("")
    assert models.killed()


def test_parse_json_reads_fenced_commented_answers():
    assert parse_json('Sure:\n```json\n{"a": 1, // one\n "b": [2,],}\n```') == {"a": 1, "b": [2]}
    assert parse_json('prefix [1, 2] suffix') == [1, 2]
    with pytest.raises(ValueError):
        parse_json("no json here")


def test_redact_hides_tokens_secrets_and_keys():
    out = redact({"world": {"app_token": "t", "webhook_secret": "s", "mcp_url": "u"}, "items": [{"api_key": "k", "n": 1}]})
    assert out == {"world": {"app_token": "(hidden)", "webhook_secret": "(hidden)", "mcp_url": "u"}, "items": [{"api_key": "(hidden)", "n": 1}]}


# --- new: the copies work on this project's dependencies --------------------------------------------------------------

def test_stub_model_answers_through_models_chat(monkeypatch, serve):
    import stub_model
    monkeypatch.setenv("STUB_MODEL_URL", serve(stub_model.app) + "/v1")
    monkeypatch.setenv("STUB_MODEL_KEY", "stub")
    models, run = llm.Models(_cfg(), killed=lambda: False), Run("stub-model")
    assert asyncio.run(models.chat("r", run, "Answer with OK.", "hello")) == "OK"
    assert asyncio.run(models.chat_json("r", run, "Answer with JSON.", "hi")) == {"echo": "hi"}
    assert len(run.calls) == 2 and run.cost_usd > 0           # metered: tokens times the configured price


def test_mcp_server_and_client_round_trip(serve):
    async def add(a):
        if "x" not in a:
            raise ToolError("x is required")
        return {"sum": a["x"] + a.get("y", 0)}
    server = make_server("test", "0.0.0", [Tool("add", "Add two numbers.", obj({"x": {"type": "number"}, "y": {"type": "number"}}), add)])
    url = serve(http_app(server)) + "/mcp"

    async def go():
        remote = Remote(url, timeout=10)
        try:
            tools = await remote.list_tools()
            assert [t["name"] for t in tools] == ["add"]
            assert await remote.call("add", {"x": 2, "y": 3}) == {"sum": 5}
            with pytest.raises(ToolError, match="x is required"):
                await remote.call("add", {})
        finally:
            await remote.close()
    asyncio.run(go())


def test_a_model_reported_down_with_a_400_hands_its_calls_to_a_backup(monkeypatch, serve):
    """NVIDIA, 2026-12-21: Nemotron 3 Ultra answered every call with 400 "DEGRADED function cannot be invoked"."""
    import stub_model
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    hits = []

    async def degraded(request):
        hits.append(1)
        return JSONResponse({"status": 400, "title": "Bad Request",
                             "detail": "Function id '948fe171-ce7a-4332-8bc0-5e14e90259f9': DEGRADED function cannot be invoked"}, status_code=400)
    down = serve(Starlette(routes=[Route("/v1/chat/completions", degraded, methods=["POST"])])) + "/v1"
    monkeypatch.setenv("STUB_MODEL_URL", serve(stub_model.app) + "/v1")
    monkeypatch.setenv("STUB_MODEL_KEY", "stub")
    # asyncio.sleep is not patched here: that would patch it for the test servers' own loops too (one retry waits 1 s)
    monkeypatch.setattr(llm, "_DOWN", {})
    cfg = {"providers": {"down": {"base_url": down, "key_env": "STUB_MODEL_KEY"}, "stub": {"base_url_env": "STUB_MODEL_URL", "key_env": "STUB_MODEL_KEY"}},
           "models": {"large": {"provider": "down", "id": "ultra", "backup": ["spare"]}, "spare": {"provider": "stub", "id": "super"}},
           "routes": {"r": {"model": "large"}}}
    run = Run("ultra")
    assert asyncio.run(llm.Models(cfg, killed=lambda: False).chat("r", run, "Answer with OK.", "hi")) == "OK"
    assert len(hits) == 2 and "backup super" in run.model      # two misses on the downed model, then the backup answered
    # a plain bad request is still a refusal: no backup, no retry loop
    assert not llm.service_down('{"detail": "Unknown parameter: foo"}')


def test_a_key_refused_by_one_service_hands_the_call_to_the_next_model(monkeypatch):
    # Found in the final's first attempt (2026-12-25): OpenRouter answered "401: API key expired" and the chain stopped
    # there, before the next provider's model; the run failed.
    monkeypatch.setenv("NOPE", "k")
    cfg = {"providers": {"p": {"base_url": "http://x", "key_env": "NOPE"}},
           "models": {"large": {"provider": "p", "id": "big", "backup": ["b1", "b2"]}, "b1": {"provider": "p", "id": "expired"},
                      "b2": {"provider": "p", "id": "last"}},
           "routes": {"implement": {"model": "large"}}}
    calls = []

    async def fake(m, system, user, max_tokens, temperature):
        calls.append(m["id"])
        if m["id"] == "big":
            raise RuntimeError("model http 503: Service Unavailable")
        if m["id"] == "expired":
            raise llm.Refused('model http 401: {"error":{"message":"API key expired.","code":401}}')
        return "answer", {"prompt_tokens": 1, "completion_tokens": 1}, "stop"

    async def no_wait(_):
        return None

    monkeypatch.setattr(llm, "stream_chat", fake)
    monkeypatch.setattr(llm.asyncio, "sleep", no_wait)
    monkeypatch.setattr(llm, "_DOWN", {})
    models = llm.Models(cfg, killed=lambda: False)
    assert asyncio.run(models.chat("implement", Run(), "s", "u")) == "answer"
    assert calls == ["big", "big", "expired", "last"]
    calls.clear()
    llm._DOWN["big"] = 0
    asyncio.run(models.chat("implement", Run(), "s", "u"))
    assert calls == ["big", "big", "last"]                      # the refused key is passed over for a while
