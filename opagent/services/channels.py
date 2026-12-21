"""Delivery channels other than the Factory, and the local wiring.

A product's registry entry names its channel (`delivery_channel.kind`) and settings; the pilot agent asks
`Ports.channel(product)` and never names a product. A second product on a new kind of channel needs one class here and
one registry entry, nothing else.

- `owner_calendar`: a service delivered by the owner in person (the spec clinic). Placing an order books the owner's
  next free session of `settings.session_minutes` inside the owner's hours, and tells the owner.
"""
from __future__ import annotations

from datetime import timedelta

from ..clock import iso, parse
from .ports import Calendar, NotAllowed, OwnerChannel


class CalendarChannel:
    kind = "owner_calendar"

    def __init__(self, calendar: Calendar, owner: OwnerChannel, clock, *, session_minutes: int = 60):
        self.calendar, self.owner, self.clock, self.minutes = calendar, owner, clock, session_minutes

    async def place(self, key: str, order: dict) -> dict:
        """order: {attendee, title, after?, minutes?}, with the product's settings (session_minutes). Books the first
        free session after `after` (default now)."""
        minutes = int(order.get("minutes") or order.get("session_minutes") or self.minutes)
        booked = await self.calendar.find(key)
        if not booked:
            after = order.get("after") or self.clock.iso()
            slots = await self.calendar.free(after, iso(parse(after) + timedelta(days=14)), minutes)
            if not slots:
                raise NotAllowed(f"no free {minutes}-minute session in the owner's hours within 14 days")
            booked = await self.calendar.book(key, start=slots[0], minutes=minutes, attendee=order["attendee"],
                                              title=order.get("title", "Session"))
        await self.owner.notify(f"notify:{key}", subject=f"Booked: {booked['title']}",
                                text=f"{booked['title']} with {booked['attendee']} at {booked['start']} "
                                     f"for {booked['minutes']} minutes.")
        return {"order_id": key, "state": "booked", "start": booked["start"], "minutes": booked["minutes"]}

    async def status(self, order_id: str) -> dict:
        b = await self.calendar.find(order_id)
        if not b:
            return {"order_id": order_id, "state": "unknown", "note": "no such booking"}
        ended = parse(b["start"]) + timedelta(minutes=b["minutes"]) <= self.clock.now()
        return {"order_id": order_id, "state": "done" if ended else "booked", "start": b["start"], "note": ""}


def local_ports(world, *, factory_url: str | None = None, factory_secret: str = "", run_id: str = "",
                session_minutes: int = 60):
    """Every port on the local world, with both delivery channels."""
    from .factory import FactoryChannel
    ports = world.ports()
    ports.delivery["owner_calendar"] = CalendarChannel(ports.calendar, ports.owner, world.clock,
                                                       session_minutes=session_minutes)
    if factory_url:
        ports.delivery["factory_contract_v1"] = FactoryChannel(factory_url, factory_secret, run_id=run_id)
    return ports
