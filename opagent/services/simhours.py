"""The ports of a Sim Hours session (T13): the agents' services, carried out with the world's MCP tools.

The world's tools are not published ahead of a run: a session learns them at its start (MCP `tools/list` on the
world's `mcp_url` with the run's `operator_token`; opagent/operator.py saves the answer to the run's folder). Until
the practice scenario shows them and they are mapped here, a session runs on `unmapped_ports`: reading finds nothing
new, and every action raises ServiceDown, so it waits in the outbox, retried with backoff, rather than being lost or
carried out somewhere it would not count. Nothing a session decides is sent anywhere until this file maps it."""
from __future__ import annotations

from .ports import Ports, ServiceDown

WHY = "the Sim Hours adapter is not mapped to the world's tools yet (opagent/services/simhours.py)"


class _Waiting:
    """Reads find nothing new; every action and lookup waits."""

    def __init__(self, what: str):
        self.what = what

    def _down(self, *a, **k):
        raise ServiceDown(f"{self.what}: {WHY}")

    async def inbox(self, since: int = 0) -> list[dict]:
        return []

    async def decisions(self, since: int = 0) -> list[dict]:
        return []

    async def events(self, since: int = 0) -> list[dict]:
        return []

    async def search(self, **filters: str) -> list[dict]:
        return []

    async def person(self, person_id: str) -> dict | None:
        return None

    async def get(self, person_id: str) -> dict | None:
        return None

    async def send(self, *a, **k):
        self._down()

    async def find(self, *a, **k):
        self._down()

    async def set(self, *a, **k):
        self._down()

    async def free(self, *a, **k):
        self._down()

    async def book(self, *a, **k):
        self._down()

    async def request(self, *a, **k):
        self._down()

    async def notify(self, *a, **k):
        self._down()

    async def ask(self, *a, **k):
        self._down()


def unmapped_ports(store=None, clock=None) -> Ports:
    return Ports(mail=_Waiting("mail"), directory=_Waiting("directory"), pipeline=_Waiting("pipeline"),
                 calendar=_Waiting("calendar"), approvals=_Waiting("approvals"), owner=_Waiting("owner channel"),
                 delivery={})
