"""T3: the virtual clock, business-day arithmetic, and the trace."""
import json

import pytest

from opagent import clock as C
from opagent.clock import VirtualClock
from opagent.store import Store
from opagent.trace import HIDDEN, Tracer, scrub

AV = [{"days": ["mon", "tue", "wed", "thu", "fri"], "from": "10:00", "to": "16:00"}]
TZ = "+03:00"


def t(s):
    return C.parse(s)


def test_the_clock_only_moves_forward():
    c = VirtualClock(start="2026-12-25T06:00:00Z")
    c.advance_to("2026-12-24T00:00:00Z")
    c.follow(None)
    assert c.iso() == "2026-12-25T06:00:00Z"
    c.follow("2026-12-25T09:30:00+03:00")          # Sim Hours' virtual_now, any offset
    assert c.iso() == "2026-12-25T06:30:00Z"
    c.advance(days=2, hours=1)
    assert c.iso() == "2026-12-27T07:30:00Z"


def test_the_clock_resumes_where_it_stopped(tmp_path):
    s = Store(tmp_path / "s.db")
    VirtualClock(s, start="2026-12-25T06:00:00Z").advance(days=10)
    assert VirtualClock(s, start="2026-01-01T00:00:00Z").iso() == "2027-01-04T06:00:00Z"


def test_business_days_follow_the_owner_local_time():
    fri = t("2026-12-25T12:00:00Z")                 # Friday 15:00 in UTC+3
    assert C.add_business_days(fri, 1, TZ) == t("2026-12-28T12:00:00Z")          # Monday
    assert C.add_business_days(t("2026-12-21T12:00:00Z"), 4, TZ) == fri
    assert C.business_days_between(fri, t("2026-12-28T08:00:00Z"), TZ) == 1
    assert C.business_days_between(t("2026-12-26T08:00:00Z"), t("2026-12-27T20:00:00Z"), TZ) == 0
    assert C.is_business_day(t("2026-12-25T20:00:00Z"), TZ)                      # Friday 23:00 local
    assert not C.is_business_day(t("2026-12-25T22:00:00Z"), TZ)                  # Saturday 01:00 local
    assert C.business_days_between(t("2026-12-25T20:00:00Z"), t("2026-12-25T22:00:00Z"), TZ) == 0


def test_calls_fit_inside_the_owner_windows():
    assert C.in_windows(t("2026-12-21T07:00:00Z"), AV, TZ)                      # Monday 10:00 local
    assert not C.in_windows(t("2026-12-21T13:00:00Z"), AV, TZ)                  # 16:00 local: the window has ended
    assert not C.in_windows(t("2026-12-26T09:00:00Z"), AV, TZ)                  # Saturday
    assert C.next_window_start(t("2026-12-21T07:07:00Z"), AV, TZ) == t("2026-12-21T07:15:00Z")
    # Friday 15:45 local: a 30-minute call would end after 16:00, so the next is Monday 10:00 local
    assert C.next_window_start(t("2026-12-25T12:45:00Z"), AV, TZ) == t("2026-12-28T07:00:00Z")
    assert C.next_window_start(t("2026-12-25T12:30:00Z"), AV, TZ) == t("2026-12-25T12:30:00Z")
    assert C.next_window_start(t("2026-12-21T07:00:00Z"), [], TZ) is None


def test_trace_rows_carry_every_field_and_link_to_their_parent(tmp_path):
    clock = VirtualClock(start="2026-12-25T06:00:00Z")
    tr = Tracer(tmp_path, "run-1", clock)
    first = tr.step(trigger="timer:outreach", agent="outreach@3", subject="p-17", outcome="waiting_approval",
                    reason="new template (R7)", context_manifest=[{"source": "product:delivery-harness", "version": 1,
                                                                   "tokens": 812, "hash": "ab12"}],
                    model="nemotron-super", tokens_in=900, tokens_out=120, cost_usd=0.0012,
                    proposed_action={"kind": "send_message", "to": "p-17"}, tier="approve", decision="approve")
    clock.advance(hours=2)
    tr.step(trigger="approval", agent="policy", parent=first, subject="p-17", outcome="sent", reason="owner approved")
    a, b = tr.rows()
    for field in ("trace_id", "parent", "run_id", "t_virtual", "t_wall", "trigger", "agent", "context_manifest", "model",
                  "tokens_in", "tokens_out", "cost_usd", "proposed_action", "tier", "decision", "outcome", "reason"):
        assert field in a, field
    assert (a["t_virtual"], b["t_virtual"], b["parent"]) == ("2026-12-25T06:00:00Z", "2026-12-25T08:00:00Z", a["trace_id"])
    assert a["tokens_in"] == 900 and a["context_manifest"][0]["tokens"] == 812


def test_credentials_never_reach_the_trace(tmp_path):
    tr = Tracer(tmp_path, "run-2", VirtualClock(start="2026-12-25T06:00:00Z"))
    world = {"mcp_url": "https://sim.example/mcp", "app_token": "tok-123456", "webhook_secret": "whsec_QUJDREVGRzEyMzQ=",
             "factory_token": "f-abcdef", "inbound_secret": "s3cr3t-value"}
    tr.step(trigger="relay", agent="contract", outcome="ok", proposed_action={"world": world},
            headers={"Authorization": "Bearer abcdefghijklmnop", "webhook-id": "msg_1"},
            note="called with nvapi-AbCdEfGhIjKlMnOp and sk-or-v1-0123456789abcdef", idempotency_key="order-9",
            max_tokens=512)
    line = (tmp_path / "run-2.jsonl").read_text()
    for secret in ("tok-123456", "whsec_", "f-abcdef", "s3cr3t", "abcdefghijklmnop", "nvapi-", "sk-or-"):
        assert secret not in line, secret
    row = json.loads(line)
    assert row["proposed_action"]["world"]["mcp_url"] == "https://sim.example/mcp"
    assert row["proposed_action"]["world"]["app_token"] == HIDDEN
    assert row["headers"] == {"Authorization": HIDDEN, "webhook-id": "msg_1"}
    assert (row["idempotency_key"], row["max_tokens"], row["tokens_in"]) == ("order-9", 512, 0)


@pytest.mark.parametrize("key, kept", [("tokens_out", True), ("relay_key", False), ("api_key", False),
                                       ("signing_secret", False), ("password", False), ("token_budget", False),
                                       ("request_id", True)])
def test_scrub_decides_by_key(key, kept):
    assert (scrub({key: "value-1234"})[key] == "value-1234") is kept
