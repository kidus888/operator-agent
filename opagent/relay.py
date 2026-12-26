"""Transport: Relay (T13a). The endpoint has no public URL: it connects out to Sim Hours' relay MCP server and pulls
each call as an item.

The loop, as Sim Hours' relay protocol has it (Factory contract v1 §9; the relay transport in its endpoint contracts):
`endpoint_inbox_next` (a long poll) → the item written down in our store (`Contract.receive`) → `endpoint_inbox_ack` →
the handler → `endpoint_reply`, before the item's deadline. The answer is stored with the call before it is sent, so
after a crash between the acknowledgement and the reply the stored answer is sent at the next start (`resume`): an
acknowledged item is never offered again, and the work is never done twice. An item polled but not acknowledged comes
again after 30 s with the same message_id, and is answered from the store. Sim Hours keeps the first reply.

The long polls and the replies use their own connections, each opened and closed by the one task that uses it: a reply
never waits behind a poll. A lost poll is not an error: the loop waits (1 s, doubling to 30 s) and connects again.
Nothing is signed over the relay; the bearer key is the authority. It is read from the environment and never logged,
and neither is any item's arguments or answer: a log line names the kind, the tool, the message id and the outcome.

Run: `uv run python -m opagent.relay --contract contract-check` (SIMHOURS_RELAY_URL, SIMHOURS_RELAY_KEY in .env)."""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any, Callable

from .contract import CONTRACTS, Contract
from .mcpx import Remote, ToolError


RESTART = 75                    # the exit code that asks the loop around the relay to start it again (scripts/relay.sh)


def no_decimals(value: Any) -> Any:
    """The reply with no number that has a decimal point: a whole one as an integer, any other as text ("0.0021").
    Sim Hours saved a reply holding a decimal number as empty (its fault, not yet fixed): our stop answer carried its
    time as 1798278231.1875277, and the stop case failed in every run (the organisers' note, 2026-12-26)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else repr(value)
    if isinstance(value, dict):
        return {k: no_decimals(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [no_decimals(v) for v in value]
    return value


def probe(stage: str, item: dict) -> None:
    """Tests make the process die here (`received`, `acked`, `answered`): nothing after this point runs."""


class Relay:
    def __init__(self, url: str, key: str, contract: Contract, *, pollers: int = 2, wait_s: int = 20,
                 concurrency: int = 8, log: Callable[[str], None] | None = None, max_poll_failures: int = 0,
                 senders: int = 4, send_limit_s: float = 25.0, max_send_failures: int = 0):
        self.url, self.contract, self.wait_s = url, contract, wait_s
        self._key = key
        self.pollers = pollers
        self.sem = asyncio.Semaphore(concurrency)
        self.tasks: set[asyncio.Task] = set()
        self.log = log or (lambda line: None)
        self.counts = {"items": 0, "replied": 0, "poll_failures": 0}
        self._outq: asyncio.Queue | None = None
        # polls failing this many times in a row end the process with RESTART, for the loop around it to start again:
        # on the last day of the Final every poll and reply failed for 8 minutes while a fresh process connected at
        # once, and two events expired unanswered (final attempt 3, 2026-12-26)
        self.max_poll_failures = max_poll_failures
        # acks and replies go out over several connections, each call held to `send_limit_s`: over one connection, one
        # reply that hung held every answer behind it, and an event answered in time was sent 8 minutes late (final
        # attempt 3, 2026-12-26: "one slow call can't block the next event", the organisers' note)
        self.senders, self.send_limit_s = max(1, senders), send_limit_s
        self.max_send_failures = max_send_failures      # sends failing this many times in a row: RESTART, as for polls
        self._send_failed = 0
        self._stop: asyncio.Event | None = None
        self.restart = False

    # --- running ---------------------------------------------------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        """Answer what a crash left unsent, then poll until `stop` is set; the last items finish before it returns."""
        self._outq, self._stop = asyncio.Queue(), stop
        senders = [asyncio.create_task(self._sender()) for _ in range(self.senders)]
        try:
            await self.resume()
            if self.contract.on_start:
                await self.contract.on_start()
            polls = [asyncio.create_task(self._poll_loop(stop)) for _ in range(self.pollers)]
            await asyncio.gather(*polls)
            if self.tasks:              # on a restart, what is unsent is sent by the next start (resume)
                await asyncio.wait(self.tasks, timeout=30 if self.restart else 60)
            if self.contract.background:                     # e.g. the world's tools, asked for after start_session
                await asyncio.wait(set(self.contract.background), timeout=30)
        finally:
            if self.contract.on_stop:
                await self.contract.on_stop()
            for _ in senders:
                await self._outq.put(None)
            await asyncio.wait(senders, timeout=self.send_limit_s + 10)

    async def resume(self) -> None:
        for row in self.contract.unsent():
            self.log(f"resume {row['kind']} {row['tool']} {row['message_id'][:12]} ({row['state']})")
            await self._finish(row["message_id"], row["kind"], row["tool"], time.monotonic())

    async def _poll_loop(self, stop: asyncio.Event) -> None:
        remote, backoff, failed = Remote(self.url, self._key, timeout=self.wait_s + 15), 1.0, 0
        try:
            while not stop.is_set():
                try:
                    # held to the long poll's own wait and a little: a poll that hangs is a failed poll, on a fresh
                    # connection next time, not minutes lost (final attempt 3: 8 minutes of polls that never ended)
                    got = await asyncio.wait_for(remote.call("endpoint_inbox_next", {"wait_s": self.wait_s}),
                                                 self.wait_s + 15)
                    backoff, failed = 1.0, 0
                except Exception as e:                       # a lost poll, the network, a refused key
                    if isinstance(e, TimeoutError):
                        await _close(remote)
                    self.counts["poll_failures"] += 1
                    failed += 1
                    if self.max_poll_failures and failed >= self.max_poll_failures:
                        self._restart(f"{failed} polls failed in a row")
                        break
                    inner = "; ".join(f"{type(x).__name__}: {str(x)[:160]}" for x in getattr(e, "exceptions", [])[:3])
                    self.log(f"poll failed ({type(e).__name__}{': ' + inner if inner else ''}); again in {backoff:.0f} s")
                    try:
                        await asyncio.wait_for(stop.wait(), backoff)
                    except TimeoutError:
                        pass
                    backoff = min(30.0, backoff * 2)
                    continue
                item = got.get("item") if isinstance(got, dict) else None
                if item:
                    task = asyncio.create_task(self.take(item))
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)
        finally:
            await remote.close()

    # --- one item ----------------------------------------------------------------------------------------------------

    async def take(self, item: dict) -> None:
        async with self.sem:
            started = time.monotonic()
            mid, kind = item["message_id"], item.get("kind", "call")
            tool = item.get("tool") or kind
            args = item.get("args")
            if kind == "webhook":
                args = {k: item.get(k) for k in ("type", "webhook_id", "target", "body")}
            elif kind == "probe":
                args = item.get("request") or {}
            self.counts["items"] += 1
            self.contract.receive(mid, tool, args, kind=kind, run_id=item.get("run_id"),
                                  deadline_ms=item.get("deadline_ms"))
            probe("received", item)
            try:
                await self._send("endpoint_inbox_ack", {"message_id": mid})
            except Exception as e:                           # not acknowledged: it may come again, and is a duplicate
                self.log(f"ack failed for {mid[:12]} ({type(e).__name__})")
            probe("acked", item)
            await self._finish(mid, kind, tool, started)

    async def _finish(self, mid: str, kind: str, tool: str | None, started: float) -> None:
        answer = await self.contract.answer(mid)
        probe("answered", {"message_id": mid})
        reply = {"message_id": mid}
        if "output" in answer:
            reply["output"] = no_decimals(answer["output"])
        else:
            reply["error"] = {"code": answer["error"]["code"]}
        row = self.contract.store.one("SELECT deadline_ms FROM endpoint_calls WHERE message_id=?", mid) or {}
        status = await self._reply(reply, row.get("deadline_ms"))
        if status:
            self.contract.replied(mid, status)
            self.counts["replied"] += 1
        outcome = "ok" if "output" in answer else f"error {answer['error']['code']}"
        self.log(f"{kind} {tool} {mid[:12]}: {outcome}, reply {status} in {1000 * (time.monotonic() - started):.0f} ms")

    async def _reply(self, reply: dict, deadline_ms: int | None = None) -> str | None:
        """endpoint_reply, tried again on a network failure until it is answered (Sim Hours says `expired` once the
        deadline has passed), or until the deadline is well past: what is left unsent the next start sends (resume)."""
        wait = 0.5
        for tries in range(8):
            try:
                got = await self._send("endpoint_reply", reply)
                return str(got.get("status") if isinstance(got, dict) else got)
            except ToolError as e:
                return f"refused: {str(e)[:80]}"
            except Exception as e:
                self.log(f"reply failed for {reply['message_id'][:12]} ({type(e).__name__}); again in {wait:.1f} s")
                if tries >= 2 and deadline_ms and time.time() > deadline_ms / 1000 + 30:
                    return None
                await asyncio.sleep(wait)
                wait = min(8.0, wait * 2)
        return None                                          # left unsent: the next start sends it (resume)

    def _restart(self, why: str) -> None:
        """End the process asking to be started again (exit RESTART): a fresh process connected at once where this
        one's calls kept failing (final attempt 3)."""
        if not self.restart:
            self.log(f"{why}: the process ends, to be started again")
        self.restart = True
        if self._stop is not None:
            self._stop.set()

    async def send_webhook(self, run_id: str, webhook_id: str, type_: str, data: dict,
                           in_reply_to: str | None = None) -> Any:
        """A run webhook to Sim Hours (run_webhook_send): the relay's twin of the signed POST to the run's hook URL."""
        args = {"run_id": run_id, "webhook_id": webhook_id, "type": type_, "data": no_decimals(data)}
        if in_reply_to:
            args["in_reply_to"] = in_reply_to
        return await self._send("run_webhook_send", args)

    # --- the one connection that sends -------------------------------------------------------------------------------

    async def _send(self, tool: str, args: dict) -> Any:
        fut = asyncio.get_running_loop().create_future()
        await self._outq.put((tool, args, fut))
        return await fut

    async def _sender(self) -> None:
        """One of the sending connections: each call is held to `send_limit_s`; one that fails for the network is
        tried by the caller again, on a fresh connection."""
        remote = Remote(self.url, self._key, timeout=self.send_limit_s)
        try:
            while (job := await self._outq.get()) is not None:
                tool, args, fut = job
                try:
                    got = await asyncio.wait_for(remote.call(tool, args), self.send_limit_s)
                    self._send_failed = 0
                    if not fut.done():
                        fut.set_result(got)
                except Exception as e:
                    if not isinstance(e, ToolError):
                        await _close(remote)                  # the next call connects again
                        self._send_failed += 1
                        if self.max_send_failures and self._send_failed >= self.max_send_failures:
                            self._restart(f"{self._send_failed} sends failed in a row")
                    else:
                        self._send_failed = 0
                    if not fut.done():
                        fut.set_exception(e)
        finally:
            await _close(remote)


async def _close(remote: Remote) -> None:
    try:
        await asyncio.wait_for(remote.close(), 5)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    from .store import Store, work_dir
    from .system import load_env

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--contract", default="contract-check", choices=sorted(CONTRACTS))
    ap.add_argument("--state", help="the store file (default: <work>/relay/<contract>.db)")
    ap.add_argument("--pollers", type=int, default=2, help="long polls open at once (Sim Hours allows 4)")
    ap.add_argument("--max-send-failures", type=int, default=4,
                    help="acks and replies failing this many times in a row end the process with 75, to be started "
                         "again; 0 never")
    ap.add_argument("--max-poll-failures", type=int, default=3,
                    help=f"polls failing this many times in a row end the process with code {RESTART}; 0: never")
    a = ap.parse_args(argv)
    load_env()
    url, key = os.environ.get("SIMHOURS_RELAY_URL", ""), os.environ.get("SIMHOURS_RELAY_KEY", "")
    if not url or not key:
        print("SIMHOURS_RELAY_URL (the relay URL from the endpoint's connect snippet) and SIMHOURS_RELAY_KEY "
              "(scripts/set_secret.sh) must be set in .env", file=sys.stderr)
        return 2
    store = Store(Path(a.state) if a.state else work_dir() / "relay" / f"{a.contract}.db")
    store.migrate()
    for f in store.path.parent.glob(store.path.name + "*"):   # it keeps the runs' door tokens: the owner's eyes only
        os.chmod(f, 0o600)
    log_path = store.path.parent / f"{a.contract}.log"

    def log(line: str) -> None:
        stamped = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {line}"
        print(stamped, flush=True)
        with log_path.open("a") as f:
            f.write(stamped + "\n")

    relay = Relay(url, key, CONTRACTS[a.contract](store), pollers=a.pollers, log=log,
                  max_poll_failures=a.max_poll_failures, max_send_failures=a.max_send_failures)

    async def go() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        log(f"relay: {a.contract}, {a.pollers} long polls; Ctrl-C stops it")
        await relay.run(stop)
        log(f"relay stopped: {relay.counts}")

    asyncio.run(go())
    return RESTART if relay.restart else 0


if __name__ == "__main__":
    sys.exit(main())
