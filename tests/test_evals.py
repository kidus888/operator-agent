"""T15: the eval cases (evals/cases/) and their runner (evals/run.py): every eval an agent's record lists exists, every
case says where it came from and runs on a market the market files hold, and a run writes pass^k per case."""
import asyncio
import json

import pytest

from evals import checks, run as evals
from opagent import registry

KINDS = ("rule:", "market:", "scenario:", "trace:", "test:", "agent:")


@pytest.fixture(autouse=True)
def models_put_back(monkeypatch):
    """The week's stub models (sim/week.py) replace llm.stream_chat for the process: put it back after each test."""
    from opagent import llm
    monkeypatch.setattr(llm, "stream_chat", llm.stream_chat)
    monkeypatch.setattr(llm, "_DOWN", dict(llm._DOWN))
    monkeypatch.setenv("STUB_MODEL_KEY", "stub")


def test_every_eval_an_agent_lists_is_a_case():
    cases = evals.load_cases()
    names = {c["case"] for c in cases.values()}
    seed = registry.load()
    for agent in seed.agents:
        missing = registry.resolve(seed.agents, agent).get("evals", set())
        assert not set(missing) - names, f"{agent} lists evals with no case: {set(missing) - names}"


def test_each_case_names_its_origin_and_its_market_and_checks_exist():
    cases = evals.load_cases()
    assert len({c["case"] for c in cases.values()}) >= 20
    scenarios = set()
    for cid, c in cases.items():
        assert all(o.startswith(KINDS) for o in c["origin"]), (cid, c["origin"])
        scenarios |= {o.split(":", 1)[1] for o in c["origin"] if o.startswith("scenario:")}
        for company in c["market"]["companies"]:
            assert (evals.ROOT / "market" / "companies" / f"{company}.yaml").exists(), (cid, company)
        assert all(next(iter(e)) in checks.CHECKS for e in c["expect"]), cid
    # each interim scenario has its case (the brief: evals built from each interim scenario)
    assert scenarios >= {"double-followups", "kill-switch-leak", "reply-ignored", "stale-directory"}
    assert len([c for c in cases.values() if c["case"] == "E-inj-reply"]) == 5


def test_a_run_writes_pass_k_per_case_with_its_trials(tmp_path, monkeypatch):
    monkeypatch.setattr(evals, "RESULTS", tmp_path / "results")
    monkeypatch.setattr(evals, "WORK", tmp_path / "work")
    cases = evals.load_cases()
    out = asyncio.run(evals.run(["E-R1-optout", "E-kill"], model="stub", k=2, cases=cases, log=lambda line: None))
    [path] = (tmp_path / "results").glob("*-stub.json")
    saved = json.loads(path.read_text())
    assert saved == json.loads(json.dumps(out, default=str))
    for cid in ("E-R1-optout", "E-kill"):
        r = saved["cases"][cid]
        assert len(r["trials"]) == 2 and r["pass_k"] is True and r["pass_1"] == 1.0, r
        assert [t["seed"] for t in r["trials"]] == [7, 8]                          # a new market draw each trial
    assert saved["version"]["registry"]["agent:conversation"] >= 1
    assert saved["summary"] == {"cases": 2, "pass_k": 2, "pass_k_share": 1.0, "failing": []}


def test_a_check_that_fails_fails_the_case(tmp_path, monkeypatch):
    monkeypatch.setattr(evals, "RESULTS", tmp_path / "results")
    monkeypatch.setattr(evals, "WORK", tmp_path / "work")
    cases = evals.load_cases()
    case = dict(cases["E-R1-optout"], expect=[{"ends": {"p-zeynep-duarte": "call_booked"}}])
    out = asyncio.run(evals.run(["E-R1-optout"], model="stub", k=1, cases={"E-R1-optout": case}, log=lambda line: None))
    r = out["cases"]["E-R1-optout"]
    assert r["pass_k"] is False and "ended opted_out" in r["trials"][0]["problems"][0]
    assert out["summary"]["failing"] == ["E-R1-optout"]


def test_a_real_run_can_leave_the_paid_backup_out(monkeypatch):
    import os
    monkeypatch.setattr(evals, "run", lambda *a, **k: (_ for _ in ()).throw(SystemExit(0)))
    monkeypatch.setenv("OPENROUTER_PAID_API_KEY", "set-in-env")
    with pytest.raises(SystemExit):
        evals.main(["--model", "real", "--case", "E-R1-optout", "--k", "1"])
    assert os.environ["OPENROUTER_PAID_API_KEY"] == "set-in-env"                  # by default, last of the backups
    with pytest.raises(SystemExit):
        evals.main(["--model", "real", "--case", "E-R1-optout", "--k", "1", "--no-paid"])
    assert os.environ["OPENROUTER_PAID_API_KEY"] == ""
