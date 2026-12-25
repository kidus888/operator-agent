"""T3: the store and the versioned registry in it."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from opagent import registry
from opagent.clock import VirtualClock
from opagent.store import MIGRATIONS, Store

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "opagent.db")
    yield s
    s.close()


def mirror_rows(store, name):
    path = store.mirror_dir / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# --- the store ----------------------------------------------------------------------------------------------------

def test_migrations_run_once(tmp_path):
    first = Store(tmp_path / "s.db")
    assert [r["version"] for r in first.all("SELECT version FROM migrations ORDER BY version")] == \
        [v for v, _, _ in MIGRATIONS]
    first.close()
    again = Store(tmp_path / "s.db")
    assert again.migrate() == []
    assert again.one("PRAGMA journal_mode")["journal_mode"] == "wal"


def test_a_failed_transaction_leaves_no_row_and_no_mirror(store):
    with store.tx():
        store.kv_set("kept", 1)
        store.mirror("t", {"kept": 1})
    with pytest.raises(RuntimeError):
        with store.tx():
            store.kv_set("lost", 2)
            with store.tx():                     # a nested call joins the outer transaction
                store.mirror("t", {"lost": 2})
            raise RuntimeError("fail after the write")
    assert store.kv_get("kept") == 1 and store.kv_get("lost") is None
    assert mirror_rows(store, "t") == [{"kept": 1}]


def test_a_killed_process_keeps_what_committed_and_nothing_else(tmp_path):
    """kill -9 in the middle of a transaction: the committed one survives whole, the open one leaves no trace."""
    code = """
import os, signal, sys
from opagent.store import Store
s = Store(sys.argv[1])
with s.tx():
    s.kv_set("a", 1); s.mirror("t", {"a": 1})
with s.tx():
    s.kv_set("b", 2); s.mirror("t", {"b": 2})
    os.kill(os.getpid(), signal.SIGKILL)
"""
    db = tmp_path / "killed.db"
    r = subprocess.run([sys.executable, "-c", code, str(db)], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert r.returncode == -9
    s = Store(db)
    assert s.kv_get("a") == 1 and s.kv_get("b") is None
    assert mirror_rows(s, "t") == [{"a": 1}]


# --- the versioned registry ---------------------------------------------------------------------------------------

@pytest.fixture
def seeded(store):
    clock = VirtualClock(store, start="2026-12-25T06:00:00Z")
    added = registry.seed_store(store, clock=clock)
    assert added == ["owner:developer v1", "product:delivery-harness v1", "product:spec-clinic v1"] + \
        [f"agent:{a} v{r['version']}" for a, r in sorted(registry.load().agents.items())]
    return store, clock


def test_seeding_twice_adds_nothing(seeded):
    store, _ = seeded
    assert registry.seed_store(store) == []
    assert registry.versions_used(store) == {"owner:developer": 1, "product:delivery-harness": 1, "product:spec-clinic": 1,
                                             **{f"agent:{a}": r["version"] for a, r in registry.load().agents.items()}}


def test_an_owner_price_change_appends_a_version_and_marks_the_old_one_replaced(seeded):
    store, clock = seeded
    clock.advance(days=3)

    def raise_price(p):
        p["offer"]["price"] = 400
        p["offer"]["pilot"].update(price_per_unit=400, max_total=2000)

    new = registry.change(store, "product", "delivery-harness", raise_price, by="owner", why="new rate", clock=clock)
    assert new["version"] == 2 and new["lineage"][-1] == {"version": 2, "by": "owner", "at": "2026-12-28T06:00:00Z", "why": "new rate"}
    v1, v2 = registry.history(store, "product", "delivery-harness")
    assert (v1["version"], v1["replaced_by"], v1["body"]["offer"]["price"]) == (1, 2, 350)
    assert (v2["version"], v2["replaced_by"], v2["body"]["offer"]["price"], v2["by"]) == (2, None, 400, "owner")
    assert registry.current(store, "product", "delivery-harness")["offer"]["price"] == 400
    assert registry.versions_used(store, ("product", "delivery-harness"), ("owner", "developer")) == \
        {"product:delivery-harness": 2, "owner:developer": 1}
    rows = mirror_rows(store, "registry")
    assert [(r["id"], r["version"]) for r in rows][-1] == ("delivery-harness", 2)
    assert len(rows) == 4 + len(registry.load().agents)          # the seed's entries, then the one change

    back = registry.rollback(store, "product", "delivery-harness", 1, by="owner", why="kept the old rate", clock=clock)
    assert back["version"] == 3 and back["offer"]["price"] == 350
    assert [x["version"] for x in back["lineage"]] == [1, 2, 3]
    assert [h["replaced_by"] for h in registry.history(store, "product", "delivery-harness")] == [2, 3, None]


@pytest.mark.parametrize("edit, expect", [
    (lambda p: p["offer"]["pilot"].update(max_total=1200), "is not price_per_unit x max_units"),
    (lambda p: p.update(owner="nobody"), "has no owner entry"),
    (lambda p: p["evidence"][0].pop("sources"), "'sources' is a required property"),
    (lambda p: p.update(id="renamed"), "id cannot change"),
])
def test_an_invalid_change_is_refused_and_stores_nothing(seeded, edit, expect):
    store, clock = seeded
    before = mirror_rows(store, "registry")
    with pytest.raises(registry.RegistryError) as e:
        registry.change(store, "product", "delivery-harness", edit, by="owner", why="test", clock=clock)
    assert any(expect in p for p in e.value.problems), e.value.problems
    assert [h["version"] for h in registry.history(store, "product", "delivery-harness")] == [1]
    assert mirror_rows(store, "registry") == before


def test_a_change_that_changes_nothing_makes_no_version(seeded):
    store, clock = seeded
    same = registry.change(store, "owner", "developer", lambda o: None, by="owner", why="nothing", clock=clock)
    assert same["version"] == 1 and len(registry.history(store, "owner", "developer")) == 1


def test_export_writes_the_current_versions_back_as_valid_entries(seeded, tmp_path):
    store, clock = seeded
    registry.change(store, "owner", "developer", lambda o: o["availability"].update(call_minutes=45),
                    by="owner", why="longer calls", clock=clock)
    out = tmp_path / "export"
    registry.export(store, out)
    seed = registry.load(out)
    assert registry.problems(seed) == []
    assert seed.owners["developer"] == registry.current(store, "owner", "developer")
    assert seed.owners["developer"]["version"] == 2
    assert seed.products == registry.current_all(store, "product")


def test_a_seed_file_edited_without_a_new_version_is_refused(store, tmp_path):
    root = tmp_path / "registry"
    shutil.copytree(registry.ROOT, root)
    registry.seed_store(store, root=root)
    path = root / "products" / "spec-clinic.yaml"
    body = yaml.safe_load(path.read_text())
    body["offer"]["price"] = 300
    path.write_text(yaml.safe_dump(body, sort_keys=False))
    with pytest.raises(registry.RegistryError, match="new version number"):
        registry.seed_store(store, root=root)
    body["version"] = 2
    body["lineage"].append({"version": 2, "by": "developer", "at": "2026-12-22", "why": "new price"})
    path.write_text(yaml.safe_dump(body, sort_keys=False))
    assert registry.seed_store(store, root=root) == ["product:spec-clinic v2"]
    assert [h["replaced_by"] for h in registry.history(store, "product", "spec-clinic")] == [2, None]
