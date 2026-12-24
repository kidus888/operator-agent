"""T4: routes come from the agent record, every call is metered, and the R12 caps and the kill switch stop a call
before it is made."""
import asyncio
import copy
import json

import pytest

from opagent import llm, registry
from opagent.clock import VirtualClock
from opagent.spend import CapReached, Spend, total_cap
from opagent.store import Store

CFG = {"providers": {"p": {"base_url": "http://unused", "key_env": "STUB_MODEL_KEY"}},
       "models": {"large": {"provider": "p", "id": "big", "in": 1.0, "out": 10.0},
                  "small": {"provider": "p", "id": "little", "in": 0.1, "out": 0.2}},
       "routes": {"large": {"model": "large"}, "small": {"model": "small"}}}
USAGE = {"prompt_tokens": 100, "completion_tokens": 50}          # $0.0006 at the large model's prices
COST = (100 * 1.0 + 50 * 10.0) / 1e6
WORST = llm.worst_case_usd(CFG["models"]["large"], "s", "u", 1000)  # ~$0.010016: the whole 1000-token allowance


def agent(id="outreach", cap=1.0, run_cap=None, route="large"):
    m = {"route": route, "cost_cap_day_usd": cap, "max_tokens_step": 1000}
    if run_cap is not None:
        m["cost_cap_run_usd"] = run_cap
    return {"id": id, "version": 3, "model": m}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPAGENT_WORK", str(tmp_path))
    monkeypatch.setenv("STUB_MODEL_KEY", "k")
    monkeypatch.setattr(llm, "_DOWN", {})
    calls = []

    async def answer(m, system, user, max_tokens, temperature):
        calls.append(m["id"])
        return "answer", USAGE, "stop"
    monkeypatch.setattr(llm, "stream_chat", answer)
    store = Store(tmp_path / "s.db")
    clock = VirtualClock(store, start="2026-12-25T07:00:00Z")      # Friday 10:00 in the owner's UTC+3

    def spend_with(total=None):
        owner = copy.deepcopy(registry.load().owners["developer"])
        if total is not None:
            next(r for r in owner["rules"] if r["id"] == "R12")["params"]["total_per_sim_day_usd"] = total
        return Spend(store, clock, owner)
    spend = spend_with()
    models = llm.Models(CFG, killed=spend.killed)
    return {"store": store, "clock": clock, "spend": spend, "spend_with": spend_with, "models": models, "calls": calls}


def ask(models, run, **kw):
    return models.chat(run.route, run, "s", "u", max_tokens=kw.pop("max_tokens", run.max_tokens or 1000), **kw)


def test_the_route_and_caps_come_from_the_agent_record_and_every_call_is_metered(env):
    spend, models = env["spend"], env["models"]
    assert total_cap(registry.load().owners["developer"]) == 3.0               # R12 in the owner entry
    run = spend.start(agent("research", route="small"), "run-1")
    assert asyncio.run(ask(models, run)) == "answer"
    assert env["calls"] == ["little"]                                          # small route: the small model
    assert (run.calls, run.tokens_in, run.tokens_out, run.model) == (1, 100, 50, "little")
    row = env["store"].one("SELECT * FROM spend")
    assert (row["day"], row["agent"], row["agent_version"], row["run_id"], row["route"], row["model"]) == \
        ("2026-12-25", "research", 3, "run-1", "small", "little")
    assert row["cost_usd"] == pytest.approx((100 * 0.1 + 50 * 0.2) / 1e6)
    mirrored = [json.loads(x) for x in (env["store"].mirror_dir / "spend.jsonl").read_text().splitlines()]
    assert len(mirrored) == 1 and mirrored[0]["agent"] == "research"
    assert spend.report() == [{"day": "2026-12-25", "agent": "research", "calls": 1, "tokens_in": 100, "tokens_out": 50,
                               "cost_usd": pytest.approx(row["cost_usd"]), "seconds": pytest.approx(row["seconds"], abs=0.1)}]


def test_an_agent_daily_cap_stops_the_call_before_it_is_made(env):
    spend, models, calls = env["spend"], env["models"], env["calls"]
    run = spend.start(agent(cap=WORST + COST / 2), "run-1")     # room for one worst case, not one call plus another
    asyncio.run(ask(models, run))
    with pytest.raises(CapReached) as e:
        asyncio.run(ask(models, spend.start(agent(cap=WORST + COST / 2), "run-2")))
    assert e.value.cap == "agent_day" and len(calls) == 1
    asyncio.run(ask(models, spend.start(agent("conversation"), "run-3")))     # another agent still has room
    assert len(calls) == 2


def test_the_daily_total_for_all_agents_stops_any_agent(env):
    spend = env["spend_with"](total=WORST + COST / 2)
    models = llm.Models(CFG, killed=spend.killed)
    asyncio.run(ask(models, spend.start(agent("outreach"), "run-1")))
    with pytest.raises(CapReached) as e:
        asyncio.run(ask(models, spend.start(agent("conversation"), "run-2")))
    assert e.value.cap == "total_day" and len(env["calls"]) == 1


def test_a_run_cap_stops_a_long_run(env):
    spend, models = env["spend"], env["models"]
    run = spend.start(agent(run_cap=WORST + COST / 2), "run-1")
    asyncio.run(ask(models, run))
    with pytest.raises(CapReached) as e:
        asyncio.run(ask(models, run))
    assert e.value.cap == "run"
    asyncio.run(ask(models, spend.start(agent(run_cap=WORST + COST / 2), "run-2")))   # a new run starts afresh


def test_the_daily_caps_start_again_at_the_owner_local_midnight(env):
    spend, models, clock = env["spend"], env["models"], env["clock"]
    clock.advance_to("2026-12-25T20:30:00Z")                                  # 23:30 local
    capped = agent(cap=WORST + COST / 2)
    asyncio.run(ask(models, spend.start(capped, "run-1")))
    with pytest.raises(CapReached):
        asyncio.run(ask(models, spend.start(capped, "run-2")))
    clock.advance_to("2026-12-25T21:00:00Z")                                  # 00:00 local: a new simulated day
    asyncio.run(ask(models, spend.start(capped, "run-3")))
    assert [r["day"] for r in spend.report()] == ["2026-12-25", "2026-12-26"]


def test_agents_running_at_once_cannot_pass_a_cap_together(env, monkeypatch):
    spend = env["spend_with"](total=WORST * 1.5)        # room for one call in flight, not two
    models = llm.Models(CFG, killed=spend.killed)

    async def go():
        started, go_on = asyncio.Event(), asyncio.Event()

        async def slow(m, system, user, max_tokens, temperature):
            started.set()
            await go_on.wait()
            return "answer", USAGE, "stop"
        monkeypatch.setattr(llm, "stream_chat", slow)
        first = asyncio.create_task(ask(models, spend.start(agent("outreach"), "run-1")))
        await started.wait()
        with pytest.raises(CapReached) as e:
            await ask(models, spend.start(agent("conversation"), "run-2"))
        assert e.value.cap == "total_day"
        go_on.set()
        assert await first == "answer"
    asyncio.run(go())
    assert spend._holds == {} and spend.spent() == pytest.approx(COST)


def test_a_failed_call_releases_its_hold_and_costs_nothing(env, monkeypatch):
    spend, models = env["spend"], env["models"]

    async def refused(*a):
        raise llm.Refused("model http 401: bad key")
    monkeypatch.setattr(llm, "stream_chat", refused)
    with pytest.raises(llm.Refused):
        asyncio.run(ask(models, spend.start(agent(), "run-1")))
    assert spend._holds == {} and spend.spent() == 0


def test_the_owner_kill_stops_calls_even_inside_a_retry_loop(env, monkeypatch):
    spend, models = env["spend"], env["models"]
    tries = []

    async def fails_then_owner_kills(m, system, user, max_tokens, temperature):
        tries.append(1)
        spend.kill(by="owner", why="pause everything")
        raise RuntimeError("model http 503: Service Unavailable")

    async def no_wait(_):
        return None
    monkeypatch.setattr(llm, "stream_chat", fails_then_owner_kills)
    monkeypatch.setattr(llm.asyncio, "sleep", no_wait)        # no test servers here, so patching sleep is safe
    with pytest.raises(llm.Killed, match="stopped by owner at 2026-12-25T07:00:00Z: pause everything"):
        asyncio.run(ask(models, spend.start(agent(), "run-1")))
    assert len(tries) == 1 and spend._holds == {}
    spend.resume()

    async def answers(*a):
        return "answer", USAGE, "stop"
    monkeypatch.setattr(llm, "stream_chat", answers)
    assert asyncio.run(ask(models, spend.start(agent(), "run-2"))) == "answer"


def test_the_kill_file_stops_every_call(env, tmp_path):
    (tmp_path / "KILL").write_text("")
    with pytest.raises(llm.Killed, match="KILL"):
        asyncio.run(ask(env["models"], env["spend"].start(agent(), "run-1")))
    assert env["calls"] == []


def test_a_route_thinking_switch_reaches_every_backup_in_its_own_spelling(monkeypatch):
    """Measured 2026-12-21 (notes/routing.md): drafts to prospects are better with thinking on. While Ultra is down its
    backups answer, so the switch must reach them, not only the route's own model."""
    import pathlib
    import yaml
    for env in ("NVIDIA_API_KEY", "OPENROUTER_API_KEY", "OPENROUTER_PAID_API_KEY"):
        monkeypatch.setenv(env, "k")
    cfg = yaml.safe_load((pathlib.Path(__file__).resolve().parent.parent / "config" / "models.yaml").read_text())
    models = llm.Models(cfg, killed=lambda: False)
    assert models.model("large")["params"] == {"chat_template_kwargs": {"enable_thinking": True}}
    assert models.model("large_fast")["params"] == {"chat_template_kwargs": {"enable_thinking": False}}
    backups = {b["id"]: b["params"] for b in models.backups("large")}
    assert backups["nvidia/nemotron-3.5-super-vl-120b-a12b"] == {"chat_template_kwargs": {"enable_thinking": True}}
    assert backups["nvidia/nemotron-3-ultra-550b-a55b:free"] == {"reasoning": {"enabled": True}}
    assert backups["moonshotai/kimi-k3.1-pro"] == {"reasoning_effort": "low"}           # no switch: its own setting
    chain = models.backups("large")                     # the paid route only after every free one has stopped answering
    assert chain[-1]["id"] == "nvidia/nemotron-3-ultra-550b-a55b:nitro" and chain[-1]["provider"] == "openrouter_paid"
    assert all(b["provider"] != "openrouter_paid" for b in chain[:-1]) and len(chain) == 5
    assert {b["id"]: b["params"] for b in models.backups("large_fast")}["nvidia/nemotron-3.5-super-vl-120b-a12b"] == \
        {"chat_template_kwargs": {"enable_thinking": False}}
    assert models.model("small")["params"] == {}
