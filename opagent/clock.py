"""Virtual time, and the business-day and availability arithmetic the rules need.

The sales week runs on a virtual clock (plan A7). Locally it is discrete-event: when no work is due, the scheduler (T9)
moves the clock to the next due timer, so four weeks pass as fast as the models answer. Under Sim Hours the clock
follows the `virtual_now` each call brings. Either way it never goes backwards, and it is kept in the store, so a
restart resumes at the time it stopped.

Business days are Monday to Friday in the owner's local time (`utc_offset` from the owner entry); there are no
holidays."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

UTC = timezone.utc
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def parse(t: str | datetime) -> datetime:
    """An aware UTC datetime from an ISO string ("...Z" or with an offset) or a datetime; naive values are UTC."""
    if isinstance(t, str):
        t = datetime.fromisoformat(t.strip().replace("Z", "+00:00"))
    return (t.replace(tzinfo=UTC) if t.tzinfo is None else t).astimezone(UTC)


def iso(t: datetime) -> str:
    return parse(t).strftime("%Y-%m-%dT%H:%M:%SZ")


class VirtualClock:
    KEY = "clock.virtual_now"

    def __init__(self, store=None, start: str | datetime | None = None):
        """Resumes from the store if it holds a time; else starts at `start`, else now (UTC, whole seconds)."""
        self.store = store
        stored = store.kv_get(self.KEY) if store is not None else None
        self._now = parse(stored or start or datetime.now(UTC).replace(microsecond=0))
        self._save()

    def now(self) -> datetime:
        return self._now

    def iso(self) -> str:
        return iso(self._now)

    def advance_to(self, t: str | datetime) -> datetime:
        """Move forward to `t`. A time in the past changes nothing: the clock never goes back."""
        t = parse(t)
        if t > self._now:
            self._now = t
            self._save()
        return self._now

    def advance(self, **delta: float) -> datetime:
        return self.advance_to(self._now + timedelta(**delta))

    def follow(self, virtual_now: str | None) -> datetime:
        """Take Sim Hours' `virtual_now` from a call; a call without one, or an older one, changes nothing."""
        return self.advance_to(virtual_now) if virtual_now else self._now

    def _save(self) -> None:
        if self.store is not None:
            self.store.kv_set(self.KEY, iso(self._now))


# --- the owner's local time ---------------------------------------------------------------------------------------

def offset(utc_offset: str) -> timezone:
    """'+03:00' -> a fixed timezone."""
    sign = -1 if utc_offset.startswith("-") else 1
    hours, minutes = utc_offset.lstrip("+-").split(":")
    return timezone(sign * timedelta(hours=int(hours), minutes=int(minutes)))


def local(t: datetime, utc_offset: str) -> datetime:
    return parse(t).astimezone(offset(utc_offset))


def is_business_day(t: datetime, utc_offset: str) -> bool:
    return local(t, utc_offset).weekday() < 5


def add_business_days(t: datetime, n: int, utc_offset: str) -> datetime:
    """`n` business days after `t`, at the same local time of day. From a weekend, the count starts on Monday."""
    lt = local(t, utc_offset)
    while n > 0:
        lt += timedelta(days=1)
        if lt.weekday() < 5:
            n -= 1
    return lt.astimezone(UTC)


def business_days_between(a: datetime, b: datetime, utc_offset: str) -> int:
    """How many business days have begun after `a`'s local date, up to and including `b`'s (0 if b is not later)."""
    da, db = local(a, utc_offset).date(), local(b, utc_offset).date()
    n, d = 0, da
    while d < db:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def in_windows(t: datetime, windows: list[dict], utc_offset: str) -> bool:
    """Whether `t` falls inside one of the owner's availability windows ({days, from, to}, local time, `to` exclusive)."""
    lt = local(t, utc_offset)
    day, at = DAYS[lt.weekday()], lt.time().replace(tzinfo=None)
    return any(day in w["days"] and _hm(w["from"]) <= at < _hm(w["to"]) for w in windows)


def next_window_start(t: datetime, windows: list[dict], utc_offset: str, minutes: int = 30) -> datetime | None:
    """The earliest time at or after `t`, on a whole quarter hour, when a call of `minutes` fits inside one window.
    None if nothing fits in the next 14 days."""
    tz = offset(utc_offset)
    lt = local(t, utc_offset)
    start = lt.replace(second=0, microsecond=0)
    if start < lt:
        start += timedelta(minutes=1)
    start += timedelta(minutes=(-start.minute) % 15)
    for day in range(15):
        d = (start + timedelta(days=day)).date()
        for w in sorted((w for w in windows if DAYS[d.weekday()] in w["days"]), key=lambda w: w["from"]):
            begin = datetime.combine(d, _hm(w["from"]), tz)
            end = datetime.combine(d, _hm(w["to"]), tz)
            cand = max(begin, start)
            cand += timedelta(minutes=(-cand.minute) % 15)
            if cand + timedelta(minutes=minutes) <= end:
                return cand.astimezone(UTC)
    return None
