"""The owner, played from market/owner_script.yaml: approvals, edits, refusals, answers, and changes to the business.

`play(world, store)` is called by the sales week runner (T11) after each step:
- every approval request still pending in the world is answered once its time comes: inside the owner's hours, after
  a delay the seed fixes for that request. The first matching entry of `decisions` decides (`default` otherwise).
  While the owner is away, the stand-in answers what the owner entry lets them approve; the rest waits.
- every question the agents asked (ask_owner) gets the script's answer;
- every change whose day and time came is made to the registry (a price, a rule), once, through `registry.change`,
  so it is checked like any other change and is live at each agent's next run.

What the owner did is kept in its own SQLite file, so a restarted run neither answers twice nor misses an answer.
"""
from __future__ import annotations

import copy
import json
import random
import re
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from opagent import claims, registry
from opagent.clock import _hm, in_windows, local, next_window_start, offset, parse
from opagent.store import Store

ROOT = Path(__file__).resolve().parent
OWNER_DB = [(1, "what the owner did", """
    CREATE TABLE done (key TEXT PRIMARY KEY, what TEXT NOT NULL, kind TEXT, entry TEXT, at TEXT NOT NULL);
    CREATE TABLE seen (name TEXT PRIMARY KEY, seq INTEGER NOT NULL);
"""), (2, "the kind of message each answered request was", """
    ALTER TABLE done ADD COLUMN message_kind TEXT;
""")]
SIGNATURE_SPLIT = re.compile(r"\n\s*\n(?=[^\n]*$)")          # the last paragraph: the signature


class ScriptError(ValueError):
    pass


def load_script(path: Path | str = ROOT / "owner_script.yaml") -> dict:
    s = yaml.safe_load(Path(path).read_text())
    for d in s.get("decisions", []):
        if d.get("decision") not in ("approved", "edited", "refused"):
            raise ScriptError(f"{d.get('id')}: decision must be approved, edited or refused")
        if d["decision"] == "edited" and not d.get("edit"):
            raise ScriptError(f"{d['id']}: an edit needs `edit`")
        for op in d.get("edit", []):
            if len(op) != 1 or next(iter(op)) not in EDITS:
                raise ScriptError(f"{d['id']}: unknown edit {op}; known: {sorted(EDITS)}")
    for c in s.get("changes", []):
        if c.get("kind") not in ("product", "owner") or not (c.get("set") or c.get("add_rule")):
            raise ScriptError(f"{c.get('id')}: a change sets fields of a product or adds an owner rule")
    return s


class OwnerScript:
    def __init__(self, script: dict, path, clock, *, start: str, seed: int = 0, owner_id: str | None = None):
        """`start`: when day 1 begins (an ISO time); `path`: the owner's own SQLite file."""
        self.s, self.clock, self.seed = script, clock, seed
        self.owner_id = owner_id or script["owner"]
        self.start = parse(start)
        self.db = Store(path, migrations=OWNER_DB)

    # --- time --------------------------------------------------------------------------------------------------------

    def day(self, t: datetime | None = None) -> int:
        return int(((t or self.clock.now()) - self.start).total_seconds() // 86400) + 1

    def away(self, t: datetime | None = None) -> dict | None:
        d = self.day(t)
        return next((a for a in self.s.get("away", []) if d in a["days"]), None)

    def answer_at(self, request: dict, owner: dict) -> datetime:
        """When the request is answered: its arrival, then the next moment inside the owner's hours, plus the delay."""
        lo, hi = self.s["answers"]["pilot_order_minutes" if request["kind"] == "pilot_order" else "within_minutes"]
        delay = timedelta(minutes=random.Random(f"{self.seed}:{request['key']}").uniform(lo, hi))
        av = owner["availability"]
        at = parse(request["at"])
        if not in_windows(at, av["windows"], av["utc_offset"]):
            at = next_window_start(at, av["windows"], av["utc_offset"], minutes=1) or at
        return at + delay

    def back_at(self) -> datetime | None:
        """When the owner is back from the current time away (the start of the day after it), or None."""
        a = self.away()
        return self.start + timedelta(days=max(a["days"])) if a else None

    def next_due(self, world, store) -> datetime | None:
        """The next moment the owner has something to do: a change's time, a request's answer time (or the owner's
        return, for one the stand-in may not answer), a question to answer."""
        owner = registry.current(store, "owner", self.owner_id)
        times = [self._change_at(c, owner) for c in self.s.get("changes", []) if not self._done(f"change:{c['id']}")]
        may = (owner.get("stand_in") or {}).get("may_approve", [])
        for r in world.db.all("SELECT key, kind, at FROM approvals WHERE status='pending'"):
            if self._done(f"decision:{r['key']}"):
                continue
            t = self.answer_at({"key": r["key"], "kind": r["kind"], "at": r["at"]}, owner)
            if r["kind"] not in may and self.away(max(t, self.clock.now())):
                t = self.start + timedelta(days=max(self.away(max(t, self.clock.now()))["days"]))
            times.append(t)
        if world.db.one("SELECT 1 FROM owner_out WHERE kind='ask' AND seq > ?", self._seen("asks")):
            times.append(self.clock.now())
        return min(times) if times else None

    # --- decisions -----------------------------------------------------------------------------------------------------

    def _nth(self, kind: str, message_kind: str | None = None) -> int:
        if message_kind is None:
            return self.db.one("SELECT COUNT(*) AS n FROM done WHERE what='decision' AND kind=?", kind)["n"] + 1
        return self.db.one("SELECT COUNT(*) AS n FROM done WHERE what='decision' AND kind=? AND message_kind=?", kind,
                           message_kind)["n"] + 1

    def decide(self, request: dict, owner: dict) -> dict | None:
        """The answer to one approval request: {decision, by, edited, note}, or None while it waits for the owner."""
        payload = request["payload"]
        action = payload if isinstance(payload, dict) else {}
        away = self.away()
        if away:
            stand_in = owner.get("stand_in") or {}
            if request["kind"] not in stand_in.get("may_approve", []):
                return None                               # waits for the owner's return
        def nth(when: dict) -> int:
            return self._nth(request["kind"], action.get("message_kind") if "message_kind" in when else None)
        entry = next((d for d in self.s.get("decisions", []) if _matches(d.get("when", {}), request, action,
                                                                           nth(d.get("when", {})))),
                     self.s.get("default", {"decision": "approved"}))
        by = "stand_in" if away else "owner"
        out = {"decision": entry["decision"], "by": by, "note": entry.get("note", ""), "edited": None,
               "rule": entry.get("id", "default")}
        if away and out["decision"] == "edited":            # the stand-in approves; teaching style is the owner's
            out.update(decision="approved", note="Approved by the stand-in.")
        if out["decision"] == "edited":
            out["edited"] = {"body": edit_body(action.get("body", ""), entry["edit"])}
        return out

    def play(self, world, store) -> list[dict]:
        """Answer what is due, and make the changes whose time came. Returns what was done."""
        done = []
        owner = registry.current(store, "owner", self.owner_id)
        now = self.clock.now()
        for c in self.s.get("changes", []):
            if self._done(f"change:{c['id']}") or now < self._change_at(c, owner):
                continue
            self.apply(c, store)
            done.append({"change": c["id"]})
        for r in world.db.all("SELECT * FROM approvals WHERE status='pending' ORDER BY at, key"):
            if self._done(f"decision:{r['key']}"):
                continue
            request = {"key": r["key"], "kind": r["kind"], "at": r["at"], "payload": _json(r["payload"])}
            if now < self.answer_at(request, owner):
                continue
            d = self.decide(request, owner)
            if d is None:
                continue
            world.decide(r["key"], d["decision"], by=d["by"], edited=d["edited"], note=d["note"])
            self._mark(f"decision:{r['key']}", "decision", r["kind"], d["rule"],
                       message_kind=request["payload"].get("message_kind") if isinstance(request["payload"], dict)
                       else None)
            done.append({"key": r["key"], **d})
        for q in world.db.all("SELECT * FROM owner_out WHERE kind='ask' AND seq > ? ORDER BY seq", self._seen("asks")):
            world.owner_says("answer", {"question_key": q["key"], "text": self.s.get("questions", {}).get("default", "")},
                             event_id=f"owner-answer-{q['key']}")
            self._set_seen("asks", q["seq"])
            done.append({"answered": q["key"]})
        return done

    # --- changes -------------------------------------------------------------------------------------------------------

    def _change_at(self, c: dict, owner: dict) -> datetime:
        tz = owner["availability"]["utc_offset"]
        day = local(self.start, tz).date() + timedelta(days=c["day"] - 1)
        return datetime.combine(day, _hm(c.get("at", "09:00")), offset(tz))

    def apply(self, c: dict, store) -> dict:
        """Make one change through the registry, so it is checked like any other."""
        at = self.clock.iso()

        def edit(body: dict) -> None:
            for path, value in (c.get("set") or {}).items():
                *parents, leaf = path.split(".")
                node = body
                for k in parents:
                    node = node[k]
                node[leaf] = value
            if c.get("add_rule"):
                r = copy.deepcopy(c["add_rule"])
                r.setdefault("since", at[:10])
                r.setdefault("source", {"kind": "owner"})
                r["source"].setdefault("at", at[:10])
                body["rules"] = [x for x in body["rules"] if x["id"] != r["id"]] + [r]
        result = registry.change(store, c["kind"], c["entry"], edit, by=self.owner_id, why=c["why"], clock=self.clock)
        self._mark(f"change:{c['id']}", "change", c["kind"], c["entry"])
        return result

    # --- bookkeeping ---------------------------------------------------------------------------------------------------

    def _done(self, key: str) -> bool:
        return bool(self.db.one("SELECT 1 FROM done WHERE key=?", key))

    def _mark(self, key: str, what: str, kind: str, entry: str, *, message_kind: str | None = None) -> None:
        self.db.execute("INSERT OR IGNORE INTO done (key, what, kind, entry, at, message_kind) VALUES (?, ?, ?, ?, ?, ?)",
                        key, what, kind, entry, self.clock.iso(), message_kind)

    def _seen(self, name: str) -> int:
        r = self.db.one("SELECT seq FROM seen WHERE name=?", name)
        return r["seq"] if r else 0

    def _set_seen(self, name: str, seq: int) -> None:
        self.db.execute("INSERT INTO seen (name, seq) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET seq=excluded.seq",
                        name, seq)

    def changes_made(self) -> list[dict]:
        return self.db.all("SELECT * FROM done WHERE what='change' ORDER BY at")

    def decisions_made(self) -> list[dict]:
        return self.db.all("SELECT * FROM done WHERE what='decision' ORDER BY at")


def _json(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return {}


def _matches(when: dict, request: dict, action: dict, nth: int) -> bool:
    if "kind" in when and request["kind"] != when["kind"]:
        return False
    if "action" in when and action.get("kind") != when["action"]:
        return False
    if "message_kind" in when and action.get("message_kind") != when["message_kind"]:
        return False
    if "nth" in when and nth != when["nth"]:
        return False
    if when.get("offers_discount"):
        body = action.get("body", "") or ""
        if not any(f.kind == "percent" and f.discount for f in claims.figures(body)):
            return False
    return True


# --- the owner's edits ---------------------------------------------------------------------------------------------

def _split(body: str) -> tuple[str, str]:
    """(the message, its signature): the signature is the last paragraph, kept as it is (R10)."""
    parts = SIGNATURE_SPLIT.split(body.rstrip(), maxsplit=1)
    return (parts[0], parts[1]) if len(parts) == 2 else (body, "")


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def _drop_sentences(text: str, pattern: str) -> str:
    paras = []
    for para in text.split("\n\n"):
        kept = [s for s in _sentences(para) if not re.search(pattern, s)]
        if kept:
            paras.append(" ".join(kept))
    return "\n\n".join(paras)


def _replace_last_question(text: str, question: str) -> str:
    paras = text.split("\n\n")
    for i in range(len(paras) - 1, -1, -1):
        ss = _sentences(paras[i])
        for j in range(len(ss) - 1, -1, -1):
            if ss[j].endswith("?"):
                ss[j] = question
                paras[i] = " ".join(ss)
                return "\n\n".join(paras)
    return text + "\n\n" + question


def _max_sentences(text: str, n: int) -> str:
    """The first sentences, at most `n` in all; a closing question is kept as the last one. A greeting ("Hi Dana,")
    is not a sentence and stays."""
    paras = [(p.strip(), p.strip().endswith(",")) for p in text.split("\n\n") if p.strip()]
    flat = [(i, s) for i, (p, greeting) in enumerate(paras) if not greeting for s in _sentences(p)]
    if len(flat) <= n:
        return text
    keep = flat[: n - 1] + [flat[-1]] if flat[-1][1].endswith("?") else flat[:n]
    out = []
    for i, (p, greeting) in enumerate(paras):
        kept = [p] if greeting else [s for j, s in keep if j == i]
        if kept:
            out.append(" ".join(kept))
    return "\n\n".join(out)


EDITS = {"drop_sentences": _drop_sentences, "replace_last_question": _replace_last_question,
         "max_sentences": _max_sentences}


def edit_body(body: str, ops: list[dict]) -> str:
    """The owner's edit: each op on the message, the signature kept as it is."""
    text, signature = _split(body)
    for op in ops:
        (name, arg), = op.items()
        text = EDITS[name](text, arg)
    return text + ("\n\n" + signature if signature else "")

