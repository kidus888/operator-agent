"""The state store: one SQLite file in WAL mode, changed only inside transactions.

Every task adds the tables it needs as a numbered migration (T3: the registry and a key-value table; T4: spend;
T7: memory; T8: people, outbox, runs and events; T13a: endpoint calls; T13: operator sessions); a migration runs once, in order, and the store records which ran. `tx()` is the one way to change more than one row at once, so a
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
    (3, "T7: memory, the threads, commitments, summaries and suppression", """
        -- Memory in three scopes. An entry is never changed: a new value for the same (scope, subject, key) is a new
        -- row, and the old row points to it. Forgetting erases the value and keeps only that something was erased.
        CREATE TABLE memory (
            id            INTEGER PRIMARY KEY,
            scope         TEXT NOT NULL CHECK (scope IN ('prospect', 'work', 'business')),
            subject       TEXT NOT NULL,      -- prospect: a person or company id; work: a person, order or 'system'; business: the owner or a product id
            key           TEXT NOT NULL,
            value         TEXT,               -- JSON; NULL once forgotten
            source_kind   TEXT NOT NULL,      -- inbound | outbound | owner | research | agent | system
            source_id     TEXT NOT NULL,      -- the message, owner event or trace step it came from
            by            TEXT NOT NULL,      -- who wrote it: agent id@version, owner or system
            at            TEXT NOT NULL,      -- virtual time
            replaced_by   INTEGER REFERENCES memory (id),
            forgotten_at  TEXT
        );
        CREATE INDEX memory_current ON memory (scope, subject, key) WHERE replaced_by IS NULL;
        -- Our record of each thread: what we sent and what we received, one row per message however often it arrived.
        CREATE TABLE messages (
            seq           INTEGER PRIMARY KEY,
            event_id      TEXT NOT NULL UNIQUE,
            subject       TEXT NOT NULL,      -- the person id
            thread        TEXT NOT NULL,
            direction     TEXT NOT NULL CHECK (direction IN ('in', 'out')),
            from_addr     TEXT,
            to_addr       TEXT,
            title         TEXT,               -- the subject line
            body          TEXT,               -- NULL once forgotten
            at            TEXT NOT NULL,
            forgotten_at  TEXT
        );
        CREATE INDEX messages_thread ON messages (subject, thread, seq);
        -- Promises, ours and theirs: a table, so no summary can lose one.
        CREATE TABLE commitments (
            id            INTEGER PRIMARY KEY,
            key           TEXT NOT NULL UNIQUE,
            subject       TEXT NOT NULL,
            thread        TEXT,
            by            TEXT NOT NULL CHECK (by IN ('us', 'them')),
            text          TEXT,               -- NULL once forgotten
            source_id     TEXT NOT NULL,      -- the message it was made in
            made_at       TEXT NOT NULL,
            due_at        TEXT NOT NULL,
            due_guessed   INTEGER NOT NULL DEFAULT 0,
            extracted_by  TEXT NOT NULL,      -- a model id, heuristic, or the agent that made it
            status        TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'cancelled')),
            closed_by     TEXT,
            closed_at     TEXT,
            note          TEXT
        );
        CREATE INDEX commitments_open ON commitments (subject, due_at) WHERE status = 'open';
        -- A thread's earlier messages, summarized once up to a message.
        CREATE TABLE summaries (
            subject       TEXT NOT NULL,
            thread        TEXT NOT NULL,
            upto_seq      INTEGER NOT NULL,
            text          TEXT NOT NULL,
            made_by       TEXT NOT NULL,      -- a model id, or digest
            at            TEXT NOT NULL,
            PRIMARY KEY (subject, thread, upto_seq)
        );
        -- Addresses never to contact again, kept only as a keyed hash.
        CREATE TABLE suppression (
            hash          TEXT PRIMARY KEY,   -- HMAC-SHA256 of the lowercased address with this store's own key
            kind          TEXT NOT NULL,      -- forgotten | opted_out
            at            TEXT NOT NULL,
            why           TEXT NOT NULL,
            erased        INTEGER NOT NULL DEFAULT 0
        );
    """),
    (4, "T8: people, the outbox, runs, leases, events, timers, inbound mail, pilots, approvals", """
        -- The pipeline of record: one row per person, the only place their stage and contact counts live (S4).
        CREATE TABLE people (
            id                    TEXT PRIMARY KEY,
            company               TEXT NOT NULL,
            name                  TEXT,              -- NULL once forgotten
            role                  TEXT,
            address               TEXT,              -- lowercased; NULL once forgotten
            address_source        TEXT NOT NULL,     -- JSON {kind: directory | sender | referral, event}
            stage                 TEXT NOT NULL,     -- new | qualified | unfit | contacted | replied | call_booked | pilot_agreed | pilot_ordered | declined | opted_out | forgotten
            product               TEXT,
            fit_score             REAL,
            fit_reasons           TEXT,              -- JSON list
            thread                TEXT,              -- the mail thread with them
            first_messages        INTEGER NOT NULL DEFAULT 0,
            followups_since_reply INTEGER NOT NULL DEFAULT 0,
            calls_booked          INTEGER NOT NULL DEFAULT 0,
            last_sent_at          TEXT,
            last_inbound_at       TEXT,
            declined_at           TEXT,
            referred_by           TEXT,
            created_at            TEXT NOT NULL,
            updated_at            TEXT NOT NULL
        );
        CREATE UNIQUE INDEX people_address ON people (address) WHERE address IS NOT NULL;
        CREATE INDEX people_company ON people (company);
        -- Every effect outside the system, written in the same transaction as the state change that implies it.
        CREATE TABLE outbox (
            id          INTEGER PRIMARY KEY,
            key         TEXT NOT NULL UNIQUE,        -- from business ids, never a run or an attempt
            kind        TEXT NOT NULL,               -- send_message | book_call | order_pilot | approval_request | notify_owner | ask_owner | pipeline
            state       TEXT NOT NULL,               -- waiting (for the owner) | pending | sending | done | failed | refused
            action_key  TEXT,                        -- policy.Action.key(): what an approval approves
            payload     TEXT NOT NULL,               -- JSON
            agent       TEXT,
            run_id      TEXT,
            subject     TEXT,
            tier        TEXT,
            reasons     TEXT,
            result      TEXT,
            error       TEXT,
            attempts    INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        );
        CREATE INDEX outbox_state ON outbox (state, id);
        CREATE INDEX outbox_action ON outbox (action_key);
        -- One row per run of an agent; `checkpoint` is rewritten after every step, so a run resumes where it stopped.
        CREATE TABLE runs (
            run_id         TEXT PRIMARY KEY,
            agent          TEXT NOT NULL,
            agent_version  INTEGER NOT NULL,
            subject        TEXT,
            trigger        TEXT NOT NULL,            -- JSON: the event that started it
            state          TEXT NOT NULL,            -- running | done | stopped | failed | busy
            turn           INTEGER NOT NULL DEFAULT 0,
            checkpoint     TEXT NOT NULL,            -- JSON
            stop_reason    TEXT,
            started_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL
        );
        -- One agent at a time per subject (S4).
        CREATE TABLE leases (
            subject     TEXT PRIMARY KEY,
            run_id      TEXT NOT NULL,
            agent       TEXT NOT NULL,
            until       REAL NOT NULL              -- wall clock: a run that died lets go when this passes
        );
        -- What starts work: replies, new prospects, decisions, timers. Handled in order, each once.
        CREATE TABLE events (
            id          INTEGER PRIMARY KEY,
            key         TEXT NOT NULL UNIQUE,
            kind        TEXT NOT NULL,
            subject     TEXT,
            payload     TEXT NOT NULL,             -- JSON
            state       TEXT NOT NULL,             -- pending | done | skipped
            at          TEXT NOT NULL,
            handled_at  TEXT,
            note        TEXT
        );
        CREATE INDEX events_pending ON events (state, id);
        -- Timers in virtual time: follow-ups, order polls, commitments falling due (the scheduler, T9, fires them).
        CREATE TABLE timers (
            key         TEXT PRIMARY KEY,
            kind        TEXT NOT NULL,             -- the event kind it raises
            subject     TEXT,
            due_at      TEXT NOT NULL,
            payload     TEXT NOT NULL,
            state       TEXT NOT NULL DEFAULT 'pending',   -- pending | fired | cancelled
            created_at  TEXT NOT NULL
        );
        CREATE INDEX timers_due ON timers (state, due_at);
        -- Each inbound message once, with what the injection check found.
        CREATE TABLE inbound (
            event_id    TEXT PRIMARY KEY,
            subject     TEXT,
            flagged     INTEGER NOT NULL DEFAULT 0,
            signals     TEXT,                      -- JSON list
            model       TEXT,                      -- the model's verdict, when it was asked
            at          TEXT NOT NULL
        );
        CREATE TABLE pilots (
            order_id    TEXT PRIMARY KEY,
            product     TEXT NOT NULL,
            company     TEXT NOT NULL,
            person      TEXT NOT NULL,
            channel     TEXT NOT NULL,
            state       TEXT NOT NULL,             -- waiting | placed | the channel's own states | done | failed
            units       INTEGER,
            placed_at   TEXT,
            updated_at  TEXT NOT NULL,
            note        TEXT
        );
        -- The owner's decisions, for the trust ladder (R7): approvals in a row without an edit, per template.
        CREATE TABLE approvals_log (
            id          INTEGER PRIMARY KEY,
            action_key  TEXT NOT NULL,
            template    TEXT,
            decision    TEXT NOT NULL,
            by          TEXT NOT NULL,
            at          TEXT NOT NULL
        );
    """),
    (5, "T9: retry times on the outbox, duplicate inbound messages, content hashes", """
        -- After ServiceDown the row waits until next_at (virtual time) before it is tried again: backoff.
        ALTER TABLE outbox ADD COLUMN next_at TEXT;
        CREATE INDEX outbox_next ON outbox (state, next_at);
        -- The same message under a second event id, found by its content within a window.
        ALTER TABLE inbound ADD COLUMN content_hash TEXT;
        CREATE INDEX inbound_hash ON inbound (content_hash, at);
        -- Every duplicate delivery, recorded as such: the same event id again, or the same content under a new one.
        CREATE TABLE inbound_duplicates (
            id            INTEGER PRIMARY KEY,
            event_id      TEXT NOT NULL,
            duplicate_of  TEXT NOT NULL,
            why           TEXT NOT NULL CHECK (why IN ('event_id', 'content')),
            at            TEXT NOT NULL
        );
    """),
    (6, "T13a: calls Sim Hours made on our endpoint, and their answers", """
        -- One row per message id (the relay's message_id, or an HTTPS call's webhook-id): written before the work,
        -- so the same message again is never acted on twice, and its answer stored before it is sent, so a crash
        -- between answering and sending sends the stored answer again. The arguments are cleared once answered.
        CREATE TABLE endpoint_calls (
            message_id   TEXT PRIMARY KEY,
            contract     TEXT NOT NULL,
            run_id       TEXT,
            kind         TEXT NOT NULL,
            tool         TEXT,
            args         TEXT,
            idem_key     TEXT,
            state        TEXT NOT NULL CHECK (state IN ('received', 'answered', 'replied')),
            answer       TEXT,
            deliveries   INTEGER NOT NULL DEFAULT 1,
            deadline_ms  INTEGER,
            reply_status TEXT,
            received_at  REAL NOT NULL,
            answered_at  REAL,
            replied_at   REAL
        );
        CREATE INDEX endpoint_calls_idem ON endpoint_calls (contract, idem_key);
        CREATE INDEX endpoint_calls_state ON endpoint_calls (state);
    """),
    (7, "T13: operator sessions and the events delivered to them", """
        -- One row per Sim Hours run of the operator contract. `world` is the world block as start_session sent it
        -- (its MCP URL and door tokens): kept here for the run's calls, never written to a log or a trace.
        CREATE TABLE sessions (
            run_id           TEXT PRIMARY KEY,
            contract         TEXT NOT NULL,
            folder           TEXT NOT NULL,
            world            TEXT NOT NULL,
            brief            TEXT,
            goal             TEXT,
            virtual_now      TEXT,
            state            TEXT NOT NULL CHECK (state IN ('open', 'stopped')),
            world_tools      INTEGER,
            discovery_error  TEXT,
            started_at       REAL NOT NULL,
            stopped_at       REAL,
            stop_reason      TEXT
        );
        -- Every event Sim Hours delivered, once per event key within its run, in the order received; the agents take
        -- them from here (`state`).
        CREATE TABLE session_events (
            id           INTEGER PRIMARY KEY,
            run_id       TEXT NOT NULL,
            event_key    TEXT NOT NULL,
            type         TEXT,
            virtual_now  TEXT,
            payload      TEXT NOT NULL,
            message_id   TEXT NOT NULL,
            state        TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'taken', 'ignored')),
            received_at  REAL NOT NULL,
            UNIQUE (run_id, event_key)
        );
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
        self.db.execute("PRAGMA secure_delete=ON")       # freed space is zeroed, so a forgotten value leaves no trace (T7)
        self._depth = 0
        self._pending: list[tuple[str, dict]] = []
        self._after: list = []                       # what runs once the current transaction commits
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
            self._after.clear()
            raise
        else:
            self.db.execute("COMMIT")
            self._flush()
            self._depth = 0
            after, self._after = self._after, []
            for fn in after:
                fn()
        finally:
            self._depth = 0

    def after_commit(self, fn) -> None:
        """Run `fn` once the current transaction commits (at once outside one; never if it rolls back): for what
        SQLite will not do inside a transaction, such as a WAL checkpoint."""
        if self._depth:
            self._after.append(fn)
        else:
            fn()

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
