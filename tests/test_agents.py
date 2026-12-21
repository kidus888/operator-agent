"""T8: agents as registry records. A child changes only what differs and can never drop a base's exclusion; a record
that the executor could not run is refused; and a new agent joins the work by its record alone."""
import copy

import pytest

from opagent import registry
from opagent.dispatch import Dispatcher
from opagent.store import Store

SEED = registry.load()


def test_a_child_inherits_and_cannot_drop_what_the_base_excludes():
    agents = copy.deepcopy(SEED.agents)
    agents["outreach"]["context_recipe"] = {"exclude": []}
    r = registry.resolve(agents, "outreach")
    assert {"other_prospects", "pipeline", "raw_owner_notes"} <= set(r["context_recipe"]["exclude"])
    assert [s["source"] for s in r["context_recipe"]["sections"]][:2] == ["instructions", "offer"]   # the base's
    assert {"write_memory", "close_commitment", "send_message"} <= {t["name"] for t in r["tools"]}
    assert r["base_versions"] == {"base-prospect-facing": 1} and "E-R1-optout" in r["evals"]


def _problems(change):
    seed = copy.deepcopy(SEED)
    change(seed.agents)
    return registry.problems(seed)


@pytest.mark.parametrize("change, problem", [
    (lambda a: a["outreach"].update(extends="nobody"), "has no agent entry"),
    (lambda a: a["outreach"].update(extends="research"), "not abstract"),
    (lambda a: a["research"].update(extends="research"), "extends itself"),
    (lambda a: a["outreach"].update(instructions="prompts/missing.md"), "does not exist"),
    (lambda a: a["outreach"]["model"].update(route="huge"), "route 'huge'"),
    (lambda a: a["outreach"]["tools"].append({"name": "write_memory", "tier": "act", "scopes": ["business"]}),
     "beyond memory.writes"),
    (lambda a: a["lead"]["context_recipe"]["sections"].append({"source": "thread", "form": "last_k_verbatim+summary",
                                                               "budget_tokens": 500}), "exclude list"),
    (lambda a: a["research"].update(memory={"reads": ["business"], "writes": []}), "reads prospect memory"),
    (lambda a: a["pilot"].pop("triggers"), "needs triggers"),
    (lambda a: a["outreach"].update(skills=["haggling"]), "skills/haggling.md"),
    (lambda a: a["outreach"]["tools"].append({"name": "launch_rockets", "tier": "act"}), "launch_rockets"),
])
def test_an_agent_the_executor_could_not_run_is_refused(change, problem):
    found = _problems(change)
    assert any(problem in p for p in found), found


def test_the_seed_agents_are_valid():
    assert registry.problems(SEED) == []
    assert sorted(SEED.agents) == ["base-prospect-facing", "conversation", "lead", "outreach", "pilot", "research", "solo"]


def _dispatcher(store, mode="team"):
    return Dispatcher(store, None, executor=None, inbox=None, outbox=None, people=None, memory=None, mode=mode)


def test_a_new_agent_joins_by_its_record_alone(tmp_path):
    store = Store(tmp_path / "state.db")
    registry.seed_store(store)
    assert _dispatcher(store).agents_for("reply.received") == ["conversation"]
    seed = copy.deepcopy(SEED)
    seed.agents["referrals"] = {**copy.deepcopy(SEED.agents["conversation"]), "id": "referrals",
                                "role": "Follows up the colleagues a prospect names", "triggers": ["reply.received"]}
    registry.seed_store(store, seed)
    assert _dispatcher(store).agents_for("reply.received") == ["conversation", "referrals"]
    assert _dispatcher(store, "solo").agents_for("reply.received") == ["solo"]
    assert _dispatcher(store).agents_for("prospect.new") == ["research"]


def test_a_change_to_an_agent_is_live_at_its_next_run(tmp_path):
    store = Store(tmp_path / "state.db")
    registry.seed_store(store)

    def trust_sooner(a):
        next(t for t in a["tools"] if t["name"] == "send_message")["trust"]["after_clean_approvals"] = 2
    registry.change(store, "agent", "outreach", trust_sooner, by="owner", why="trusts first messages sooner")
    r = registry.agent(store, "outreach")
    assert r["version"] == 2 and next(t for t in r["tools"] if t["name"] == "send_message")["trust"] == \
        {"after_clean_approvals": 2, "then": "act_notify"}
    assert [x["version"] for x in registry.history(store, "agent", "outreach")] == [1, 2]
