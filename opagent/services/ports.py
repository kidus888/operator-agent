"""The ports: every effect outside the agent system goes through one of these, so the same agents run against the local
sandbox (services/local.py), Sim Hours (services/simhours.py, T13) or a test double.

Every implementation keeps these rules:
- **Every write takes an idempotency `key`** made from business ids (`send:<person>:<thread>:<step>`,
  `order:<company>:<offer version>`), never from a run or an attempt. The same key twice is one effect, and the
  second call returns the first result.
- **`find(key)`** says whether a write with that key happened, so the outbox can reconcile after a crash or a lost
  reply (T9) instead of guessing.
- **Errors:** a service that cannot be reached raises `ServiceDown` (try again later; the write may or may not have
  happened, so `find` first). One that refuses raises `NotAllowed` (do not retry).
- **Reads of events** (`inbox`, `decisions`, `events`) take `since`, the last sequence number already read, and return
  rows in order. A row's `event_id` is the source's own id: the inbox dedups on it (T9).

Times are ISO-8601 UTC strings ("2026-12-28T07:00:00Z") on the wire.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


class ServiceDown(Exception):
    """The service could not be reached or did not answer. Whether the write happened is unknown: `find(key)` first."""


class NotAllowed(Exception):
    """The service refused the request. Retrying the same request will not help."""


class Mail(Protocol):
    async def send(self, key: str, *, to: str, subject: str, body: str, thread: str | None = None) -> dict:
        """-> {message_id, thread, key, at}"""

    async def find(self, key: str) -> dict | None: ...

    async def inbox(self, since: int = 0) -> list[dict]:
        """Inbound messages after `since`: [{seq, event_id, from, to, subject, body, thread, at}]"""


class Directory(Protocol):
    async def search(self, **filters: str) -> list[dict]:
        """Companies matching the filters (sector, stack, size, text), each with its people: [{id, name, ..., people}]"""

    async def person(self, person_id: str) -> dict | None: ...


class Pipeline(Protocol):
    """The owner's view of each prospect's stage (a CRM). Our own state lives in the store; this is what the owner sees."""
    async def get(self, person_id: str) -> dict | None: ...

    async def set(self, key: str, person_id: str, *, stage: str, note: str = "") -> dict: ...


class Calendar(Protocol):
    """The owner's calendar."""
    async def free(self, start: str, end: str, minutes: int) -> list[str]:
        """Start times of free slots of `minutes` inside the owner's hours, between start and end."""

    async def book(self, key: str, *, start: str, minutes: int, attendee: str, title: str) -> dict:
        """-> {booking_id, key, start, minutes, attendee, title}. NotAllowed outside the owner's hours or on a taken slot."""

    async def find(self, key: str) -> dict | None: ...


class Approvals(Protocol):
    """What waits for the owner: a request per action key; the owner approves, edits or refuses it."""
    async def request(self, key: str, *, kind: str, payload: dict, summary: str) -> dict: ...

    async def find(self, key: str) -> dict | None: ...

    async def decisions(self, since: int = 0) -> list[dict]:
        """[{seq, key, decision: approved|edited|refused, by: owner|stand_in, edited: payload or None, note, at}]"""


class OwnerChannel(Protocol):
    """Notes to the owner (act-and-notify, reports, questions) and what the owner says back (answers, commands)."""
    async def notify(self, key: str, *, subject: str, text: str) -> dict: ...

    async def ask(self, key: str, *, question: str) -> dict: ...

    async def events(self, since: int = 0) -> list[dict]:
        """[{seq, event_id, kind: answer|command|message, body, at}]; commands include kill and resume."""


class Delivery(Protocol):
    """A delivery channel: how a signed deal for a product is delivered. Chosen by the product entry's
    `delivery_channel.kind`; the pilot agent never names a product."""
    kind: str

    async def place(self, key: str, order: dict) -> dict:
        """-> {order_id, state, ...}; the same key twice is one order."""

    async def status(self, order_id: str) -> dict:
        """-> {order_id, state, note, ...}"""


@dataclass
class Ports:
    mail: Mail
    directory: Directory
    pipeline: Pipeline
    calendar: Calendar
    approvals: Approvals
    owner: OwnerChannel
    delivery: dict[str, Delivery] = field(default_factory=dict)      # delivery_channel.kind -> channel

    def channel(self, product: dict) -> Delivery:
        """The delivery channel a product's registry entry names."""
        kind = product["delivery_channel"]["kind"]
        if kind not in self.delivery:
            raise NotAllowed(f"no delivery channel {kind!r} for {product['id']}; known: {sorted(self.delivery)}")
        return self.delivery[kind]

    async def place(self, product: dict, key: str, order: dict) -> dict:
        """Place an order through the product's channel, with the product's channel settings under the order's own
        fields (a product names its channel and settings, never code)."""
        settings = product["delivery_channel"].get("settings") or {}
        return await self.channel(product).place(key, {**settings, **order})
