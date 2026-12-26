"""The dispatcher's lanes (plan T17, decided 2026-12-23): events about people at different companies run at the same
time; one company's events run one after another, in order. Runs share one database connection, which is safe only while
no transaction is held across an `await`: the first test reads the code to keep it so."""
import ast
import asyncio
import json
from pathlib import Path

import pytest

import scripted_agents
from opagent import llm
from wiring import System

ROOT = Path(__file__).parents[1]
PEOPLE = {"p-dana": "quillfern", "p-ravi": "quillfern", "p-ezra": "orchardline", "p-ines": "tallowmere"}


def test_no_transaction_is_held_across_an_await():
    held = []
    for f in sorted((ROOT / "opagent").rglob("*.py")):
        for node in ast.walk(ast.parse(f.read_text())):
            if isinstance(node, (ast.With, ast.AsyncWith)) and any(
                    ast.unparse(i.context_expr).endswith("tx()") for i in node.items):
                held += [f"{f.relative_to(ROOT)}:{n.lineno}" for n in ast.walk(node) if isinstance(n, ast.Await)]
    assert held == [], "another run's code would run inside this transaction"


def _system(tmp, fake_models, monkeypatch, parallel, inflight, peaks):
    models, _ = fake_models(scripted_agents.answer)

    async def slow(m, system, user, max_tokens, temperature):     # every answer takes a while, as a real one does
        who = next((p for p in PEOPLE if p in user), "system")
        inflight.append(who)
        peaks.append(sorted(inflight))
        await asyncio.sleep(0.03)
        inflight.remove(who)
        out = scripted_agents.answer(system, user)
        return (out if isinstance(out, str) else json.dumps(out)), {"prompt_tokens": 10, "completion_tokens": 5}, "stop"
    monkeypatch.setattr(llm, "stream_chat", slow)
    s = System(tmp, models, parallel=parallel)
    for company, stack in (("orchardline", "Python (FastAPI)"), ("tallowmere", "Python (Flask)")):
        s.world.add_company(company, company.title(), sector="services", stack=stack,
                            notes="a backlog of rule changes waiting")
    s.world.add_person("p-ravi", "quillfern", "Ravi Shah", "ravi@quillfern.example", role="CTO")
    s.world.add_person("p-ezra", "orchardline", "Ezra Moss", "ezra@orchardline.example", role="engineering lead")
    s.world.add_person("p-ines", "tallowmere", "Ines Roth", "ines@tallowmere.example", role="head of engineering")
    for p in PEOPLE:
        s.go(s.dispatch.add_prospect(s.ports, p))
    return s


def test_companies_run_side_by_side_and_one_companys_people_one_after_another(tmp_path, fake_models, monkeypatch):
    inflight, peaks = [], []
    s = _system(tmp_path / "par", fake_models, monkeypatch, 3, inflight, peaks)
    s.go(s.dispatch.step(s.ports))
    runs = {(r["agent"], r["subject"]) for r in s.store.all("SELECT agent, subject FROM runs")}
    assert {("research", p) for p in PEOPLE} | {("outreach", "p-ezra"), ("outreach", "p-ines")} <= runs, \
        "in one step, each company went on from research to its first message"
    s.go(s.dispatch.until_quiet(s.ports))
    assert max(len(p) for p in peaks) == 3                               # three companies at once
    assert not [p for p in peaks if p.count("p-dana") + p.count("p-ravi") > 1 or {"p-dana", "p-ravi"} <= set(p)]
    order = [r["subject"] for r in s.store.all("SELECT subject FROM runs WHERE agent='research' ORDER BY started_at")]
    assert order.index("p-dana") < order.index("p-ravi")                 # one company's events keep their order

    one_at_a_time = _system(tmp_path / "seq", fake_models, monkeypatch, 1, [], seq_peaks := [])
    one_at_a_time.go(one_at_a_time.dispatch.until_quiet(one_at_a_time.ports))
    assert max(len(p) for p in seq_peaks) == 1
    ends = lambda x: {r["id"]: (r["stage"], r["fit_score"]) for r in x.store.all("SELECT * FROM people")}  # noqa: E731
    assert ends(s) == ends(one_at_a_time)
    waiting = lambda x: sorted(r["key"] for r in x.store.all("SELECT key FROM outbox WHERE kind='send_message'"))  # noqa: E731
    assert waiting(s) == waiting(one_at_a_time)


def test_a_run_that_fails_cancels_the_others_and_their_events_stay_pending(tmp_path, fake_models, monkeypatch):
    s = _system(tmp_path, fake_models, monkeypatch, 3, [], [])
    finished = []

    async def run(agent, subject, trigger, run_id=None):
        if subject == "p-ezra":
            await asyncio.sleep(0.01)
            raise RuntimeError("a bug in one run")
        await asyncio.sleep(0.5)
        finished.append(subject)
        return {"run_id": "r", "state": "done"}
    monkeypatch.setattr(s.executor, "run", run)
    with pytest.raises(RuntimeError, match="a bug in one run"):         # the error itself, not a group of them
        s.go(s.dispatch.step(s.ports))
    assert finished == []
    assert len(s.store.all("SELECT 1 FROM events WHERE state='pending'")) == 4


def test_a_directory_change_replaces_what_memory_holds_before_any_agent_reads_it(tmp_path, fake_models):
    """The interim scenario stale-directory: the directory was read only when a person joined, so a fact it stopped
    showing stayed current. Each step reads it again for the companies with work; a directory that is down changes
    nothing."""
    from opagent.services.ports import ServiceDown
    models, _ = fake_models(scripted_agents.answer)
    s = System(tmp_path, models)
    s.go(s.dispatch.add_prospect(s.ports, "p-dana"))
    old = s.memory.entry("prospect", "quillfern", "notes")
    s.world.add_company("quillfern", "Quillfern Analytics", sector="analytics", stack="Python (Django)",
                        notes="the backlog was cleared in December")
    pending = s.store.all("SELECT * FROM events WHERE state='pending'")
    assert s.go(s.dispatch.refresh_directory(s.ports, pending)) == ["quillfern.notes"]
    assert s.memory.get("prospect", "quillfern", "notes") == "the backlog was cleared in December"
    assert s.store.one("SELECT replaced_by FROM memory WHERE id=?", old["id"])["replaced_by"]   # lineage kept
    assert s.go(s.dispatch.refresh_directory(s.ports, pending)) == []                          # read again: no change

    async def down(**_):
        raise ServiceDown("directory down")
    s.ports.directory.search = down
    s.world.add_company("quillfern", "Quillfern Analytics", notes="changed while the directory was down")
    assert s.go(s.dispatch.refresh_directory(s.ports, pending)) == []
    assert s.memory.get("prospect", "quillfern", "notes") == "the backlog was cleared in December"
