"""The state store: one SQLite file in WAL mode, changed only inside transactions.

Every task adds the tables it needs as a numbered migration (T3: the registry and a key-value table; T4: spend); a migration
runs once, in order, and the store records which ran. `tx()` is the one way to change more than one row at once, so a
state change and the action it implies are written together or not at all (the outbox, T9, depends on it).

Durability: WAL with synchronous=FULL, so a committed transaction survives the process being killed (`kill -9`) and
the machine losing power.

Mirrors: `mirror(name, row)` queues a row for `<work dir>/mirror/<name>.jsonl`; the rows are written only once their
transaction commits, so a mirror never shows a change that was rolled back. The database stays the source of truth;
the mirrors are what a reader or a grader can open without it."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator

MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "T3: key-value and the versioned registry", """
        CREATE TABLE kv (
            key     TEXT PRIMARY KEY,
            value   TEXT NOT NULL,            -- JSON
            updated REAL NOT NULL             -- wall clock, unix seconds
        );
        CREATE TABLE registry (
            kind         TEXT NOT NULL,       -- owner | product (| agent, T8)
            id           TEXT NOT NULL,
            version      INTEGER NOT NULL,
            body         TEXT NOT NULL,       -- the entry as JSON, its own `version` and `lineage` included
            hash         TEXT NOT NULL,       -- sha256 of the canonical JSON
            by           TEXT NOT NULL,       -- who made this version: seed | owner | owner_brief | an agent id
            why          TEXT NOT NULL,
            at_virtual   TEXT,                -- the virtual time it was made, if a clock was running
            created      REAL NOT NULL,       -- wall clock
            replaced_by  INTEGER,             -- the version that replaced it; NULL for the current one
            PRIMARY KEY (kind, id, version)
        );
        CREATE INDEX registry_current ON registry (kind, id) WHERE replaced_by IS NULL;
    """),
    (2, "T4: model spend", """
        CREATE TABLE spend (
            id             INTEGER PRIMARY KEY,
            day            TEXT NOT NULL,     -- the simulated day, in the owner's local time
            agent          TEXT NOT NULL,     -- agent id
            agent_version  INTEGER,
            run_id         TEXT NOT NULL,
            route          TEXT NOT NULL,     -- large | small
            model          TEXT NOT NULL,     -- the model that answered
            tokens_in      INTEGER NOT NULL,
            tokens_out     INTEGER NOT NULL,
            cost_usd       REAL NOT NULL,     -- at the listed prices (config/models.yaml)
            seconds        REAL NOT NULL,
            t_virtual      TEXT NOT NULL,
            created        REAL NOT NULL
        );
        CREATE INDEX spend_day_agent ON spend (day, agent);
        CREATE INDEX spend_run ON spend (run_id);
    """),
]


def statements(sql: str) -> list[str]:
    """Split a migration into statements. sqlite3.complete_statement ignores semicolons inside comments and strings."""
    out, buf = [], ""
    for line in sql.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        raise ValueError(f"migration ends without a semicolon: {buf.strip()[:80]!r}")
    return out


def work_dir() -> Path:
    """Where state, run files and the kill switch live: $OPAGENT_WORK, or var/ in the working directory."""
    return Path(os.environ.get("OPAGENT_WORK", "var"))


class Store:
    def __init__(self, path: str | Path | None = None, migrations: list[tuple[int, str, str]] | None = None):
        """`migrations`: this database's own list; the agents' state store by default. The local sandbox world
        (services/local.py) passes its own, so the world and our state never share a file."""
        self.path = Path(path) if path else work_dir() / "opagent.db"
        self.migrations = MIGRATIONS if migrations is None else migrations
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None)    # autocommit; tx() opens explicit transactions
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")
        self._depth = 0
        self._pending: list[tuple[str, dict]] = []
        self.mirror_dir = self.path.parent / "mirror"
        self.migrate()

    # --- transactions and queries ---------------------------------------------------------------------------------

    @contextlib.contextmanager
    def tx(self) -> Iterator[Store]:
        """One transaction. Nested calls join the outer one; an exception anywhere rolls the whole of it back."""
        if self._depth:
            self._depth += 1
            try:
                yield self
            finally:
                self._depth -= 1
            return
        self.db.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield self
        except BaseException:
            self.db.execute("ROLLBACK")
            self._pending.clear()
            raise
        else:
            self.db.execute("COMMIT")
            self._flush()
        finally:
            self._depth = 0

    def mirror(self, name: str, row: dict) -> None:
        """Queue `row` for the `name` mirror. Outside a transaction it is written at once."""
        self._pending.append((name, row))
        if not self._depth:
            self._flush()

    def _flush(self) -> None:
        pending, self._pending = self._pending, []
        if not pending:
            return
        self.mirror_dir.mkdir(parents=True, exist_ok=True)
        for name, row in pending:
            with (self.mirror_dir / f"{name}.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False, sort_keys=True, default=str) + "\n")

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        return self.db.execute(sql, args)

    def one(self, sql: str, *args: Any) -> dict | None:
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def all(self, sql: str, *args: Any) -> list[dict]:
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    # --- key-value --------------------------------------------------------------------------------------------------

    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM kv WHERE key=?", key)
        return json.loads(row["value"]) if row else default

    def kv_set(self, key: str, value: Any) -> None:
        self.execute("INSERT INTO kv (key, value, updated) VALUES (?, ?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
                     key, json.dumps(value, sort_keys=True), time.time())

    # --- schema -----------------------------------------------------------------------------------------------------

    def migrate(self) -> list[int]:
        """Run the migrations this file has not had yet, each in its own transaction. Returns the ones that ran."""
        self.db.execute("CREATE TABLE IF NOT EXISTS migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, ran REAL NOT NULL)")
        done = {r["version"] for r in self.all("SELECT version FROM migrations")}
        ran = []
        for version, name, sql in self.migrations:
            if version in done:
                continue
            with self.tx():
                for statement in statements(sql):
                    self.db.execute(statement)
                self.execute("INSERT INTO migrations (version, name, ran) VALUES (?, ?, ?)", version, name, time.time())
            ran.append(version)
        return ran

    def close(self) -> None:
        self.db.close()
