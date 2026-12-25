"""Model calls through any OpenAI-compatible endpoint: streamed, metered, with a backup chain, spend caps and a kill switch.

From Week 2 (delivery-harness@e1e8859, harness/llm.py). Changed here:
- no order store: `Models(cfg, killed=...)` takes the kill switch as a function (default: the file `$OPAGENT_WORK/KILL`,
  `var/KILL` if unset). It may return a reason (the owner's kill) and is read before every attempt, so a retry loop
  stops too.
- a route is named by the agent record (`model.route`: large or small), not by a pipeline stage:
  `chat(route, run, system, user, ...)`. `run` is the agent run's meter (`opagent.spend.AgentRun`). Before every
  attempt, retries included, `run.reserve(worst_case)` refuses a call that could take spend past a cap (R12), and
  `run.add(...)` records each answer with the model that gave it and its seconds. Week 2's single budget per scope is
  gone; the caps come from the registry.
- a 400 whose text says the model is down ("DEGRADED function cannot be invoked": NVIDIA's Nemotron 3 Ultra on
  2026-12-21, directly and through OpenRouter's free route) is a service failure, so the backup chain takes over;
  Week 2 read every 400 as a bad request and gave up (`evidence/models/smoke-2026-12-21.txt`)."""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Callable, Protocol

import httpx2

from .jsonx import parse_json


class Meter(Protocol):
    """What a model call is metered into: an agent run (Week 2: a ledger row). `reserve` and `release` are optional."""
    model: str
    cost_usd: float

    def add(self, tokens_in: int, tokens_out: int, cost: float, *, model: str = "", seconds: float = 0.0) -> None: ...

    def reserve(self, worst_case_usd: float) -> object: ...     # raises BudgetExceeded if the call could pass a cap

    def release(self, hold: object) -> None: ...


def worst_case_usd(m: dict, system: str, user: str, max_tokens: int) -> float:
    """The most one call to `m` can cost: the prompt at ~3 characters a token (English runs nearer 4, so this
    over-counts) plus the whole answer allowance, at the model's listed prices."""
    tokens_in = (len(system) + len(user)) // 3 + 16
    return (tokens_in * float(m.get("in") or 0) + max_tokens * float(m.get("out") or 0)) / 1e6


class Refused(Exception):
    """The model service refused the request itself (bad key, unknown model, bad request): retrying will not help."""


# Words in a 4xx answer that mean the model is down, not that the request was wrong: a backup can answer instead.
# "not found for account": NVIDIA took a hosted model away (2026-12-25, the `large` route's model), so it is gone for
# this key, not a bad request: the next model must answer instead.
DOWN_WORDS = ("degraded", "cannot be invoked", "temporarily unavailable", "no endpoints", "overloaded",
              "not found for account")


def _after(chain: list[dict], at: int) -> int:
    """The next model of the chain not passed over just now (a key refused, or silent lately), else simply the next."""
    now = time.monotonic()
    return next((i for i in range(at + 1, len(chain)) if _DOWN.get(chain[i]["id"], 0) <= now), at + 1)


def service_down(detail: str) -> bool:
    return any(w in detail.lower() for w in DOWN_WORDS)


async def stream_chat(m: dict, system: str, user: str, max_tokens: int, temperature: float) -> tuple[str, dict, str]:
    """One streamed chat completion. Streaming keeps long reasoning answers alive past gateway time limits.
    Returns (text, usage, finish_reason). Usage is what the service reports, or zeros when it reports none."""
    body = {"model": m["id"], "temperature": temperature, "max_tokens": max_tokens, "stream": True, "stream_options": {"include_usage": True},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}], **(m.get("params") or {})}
    if not str(m.get("key") or "").strip():      # retrying cannot help: say so at once
        raise Refused(f"no API key for {m['id']} (is .env loaded, or SIMHOURS_MODEL_API_KEY set?)")
    text, usage, finish = [], {}, ""
    async with httpx2.AsyncClient(timeout=httpx2.Timeout(SILENCE_S, connect=15)) as http:    # the longest silence between chunks
        async with http.stream("POST", m["base_url"].rstrip("/") + "/chat/completions", headers={"Authorization": f"Bearer {m['key']}"}, json=body) as r:
            if r.status_code != 200:
                whole = (await r.aread()).decode(errors="replace")
                detail = whole[:200]
                if r.status_code in (400, 404, 422) and service_down(whole):     # judged on the whole answer: OpenRouter
                    raise RuntimeError(f"model http {r.status_code} (model down): {whole[:300]}")   # wraps it past 200 chars
                if r.status_code in (400, 401, 403, 404, 422):
                    raise Refused(f"model http {r.status_code}: {detail}")
                raise RuntimeError(f"model http {r.status_code}: {detail}")
            if "text/event-stream" not in r.headers.get("content-type", ""):     # a service that ignores stream=true answers whole
                whole = json.loads(await r.aread())
                choice = whole["choices"][0]
                return choice["message"].get("content") or "", whole.get("usage") or {}, choice.get("finish_reason") or ""
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                usage = chunk.get("usage") or usage
                for ch in chunk.get("choices") or []:
                    text.append((ch.get("delta") or {}).get("content") or "")
                    finish = ch.get("finish_reason") or finish
    return "".join(text), usage, finish


_CATALOG: dict[str, dict | None] = {}
_NO_PARAMS: set[str] = set()          # model ids whose service refused our model-specific settings
_DOWN: dict[str, float] = {}          # model id -> until when (monotonic) calls go straight to its backup
DOWN_FOR = 900                        # seconds a model that stopped answering is passed over
KEY_DOWN_FOR = 3600                   # seconds a model whose key was refused (401, 403) is passed over
MISSES_BEFORE_BACKUP = 2              # failed tries in a row (silence, 5xx, 410, 429, no connection) before the backup
SILENCE_S = 180.0                     # the longest silence allowed between a streamed answer's chunks


def answer_quickly() -> None:
    """For a client that waits on each answer (Sim Hours gives a delivery 120 s): a model silent for 40 s is not
    answering, and its backup is tried after that one miss (practice, 2026-12-25: a silent call held a delivery
    171 s)."""
    global SILENCE_S, MISSES_BEFORE_BACKUP
    SILENCE_S, MISSES_BEFORE_BACKUP = 40.0, 1


def catalog(base_url: str, key: str) -> dict | None:
    """What a metered model service offers: {model id: {"in": usd per M, "out": usd per M} or {}}, from its
    OpenAI-style /models list. None when it does not answer (then the configured ids are used as they are)."""
    if base_url in _CATALOG:
        return _CATALOG[base_url]
    out = None
    try:
        r = httpx2.get(base_url.rstrip("/") + "/models", headers={"Authorization": f"Bearer {key}"}, timeout=10)
        data = r.json().get("data") if r.status_code == 200 else None
        if isinstance(data, list):
            out = {}
            for d in data:
                if isinstance(d, dict) and d.get("id"):
                    price, p = {}, d.get("pricing") or {}
                    try:
                        if p.get("prompt") is not None:
                            price = {"in": float(p["prompt"]) * 1e6, "out": float(p.get("completion") or 0) * 1e6}
                    except (TypeError, ValueError):
                        pass
                    out[str(d["id"])] = price
    except Exception:
        out = None
    _CATALOG[base_url] = out
    if out is not None:
        print(f"model service {base_url}: {len(out)} models offered", flush=True)
    return out


NOT_CHAT = ("embed", "whisper", "tts", "guard", "safety", "rerank", "moderation", "orpheus", "transcribe", "image-gen")


def choose(role: str, wanted: str, offered: list[str], prefer: dict, avoid: str = "", fallback: str = "") -> str:
    """The model for a role on a service: the configured id if offered, else the first offered chat model that matches
    the role's preferences (config/routes.yaml gateway_prefer), else `fallback` (the builder's model: a known strong
    model beats an unknown one), else any offered chat model. `avoid`: an id not to pick unless nothing else fits."""
    chat = [o for o in offered if not any(x in o.lower() for x in NOT_CHAT)] or offered
    if wanted in offered and wanted != avoid:
        return wanted
    for pat in prefer.get(role) or []:
        for o in chat:
            if pat.lower() in o.lower() and o != avoid:
                return o
    if fallback:
        return fallback
    rest = [o for o in chat if o != avoid] or chat
    return rest[0] if rest else wanted


def thinking_params(model: dict, on: bool | None) -> dict:
    """A model's own settings for thinking on or off; {} when the route says nothing or the model has no switch."""
    if on is None:
        return {}
    style = model.get("thinking")
    if style == "template":
        return {"chat_template_kwargs": {"enable_thinking": bool(on)}}
    if style == "reasoning":
        return {"reasoning": {"enabled": bool(on)}}
    return {}


class BudgetExceeded(Exception):
    pass


class Killed(Exception):
    pass


class Models:
    def __init__(self, cfg: dict, *, gateway: dict | None = None, killed: Callable[[], bool | str | None] | None = None):
        """`killed()`: truthy stops every call; a string is the reason. Default: the file `$OPAGENT_WORK/KILL`."""
        self.cfg, self.gateway = cfg, gateway or {}
        self.killed = killed or (lambda: os.path.exists(os.path.join(os.environ.get("OPAGENT_WORK", "var"), "KILL")))
        self.last_finish = ""              # how the last answer ended ("stop", "length", ...)
        self.last_model = ""               # the model that gave the last answer

    def route(self, stage: str) -> dict:
        return self.cfg["routes"][stage]

    def model(self, stage: str) -> dict | None:
        """Resolved model for a route: {id, base_url, key, in, out, params} or None when the route uses no model.
        The route's `params` are for its own model only; its `thinking` switch reaches every backup too."""
        route = self.route(stage)
        name = route.get("model")
        return self._resolve(name, {**thinking_params(self.cfg["models"][name], route.get("thinking")),
                                    **(route.get("params") or {})}) if name else None

    def backups(self, stage: str) -> list[dict]:
        """The models a stage falls back to, in order, when its own stops answering (config `backup`). Not on a metered
        service: there the service's own models are chosen per role, and none of ours are reachable."""
        name = self.route(stage).get("model")
        if not name or _gateway(self.gateway):
            return []
        on = self.route(stage).get("thinking")
        out = [self._resolve(b, thinking_params(self.cfg["models"][b], on)) for b in self.cfg["models"][name].get("backup") or []]
        return [b for b in out if b.get("provider") != "gateway" and b["id"] != self.cfg["models"][name]["id"]
                and b.get("key")]                       # a backup whose key is not set is skipped, not tried and failed

    def _resolve(self, name: str, extra: dict | None = None) -> dict:
        m = {k: v for k, v in self.cfg["models"][name].items() if k not in ("backup", "thinking")}
        m["params"] = {**(m.get("params") or {}), **(extra or {})}
        gw = _gateway(self.gateway)
        if gw:                                   # the order offered a metered model service: use it, so cost is measured there
            m.update(base_url=gw["base_url"], key=gw["key"], id=gw.get("models", {}).get(name, m["id"]))
            return self._on_service(m, name)
        p = self.cfg["providers"][m["provider"]]
        m["base_url"] = p.get("base_url") or os.environ.get(p.get("base_url_env", ""), "")
        m["key"] = os.environ.get(p.get("key_env", ""), "")
        return self._on_service(m, name) if m["provider"] == "gateway" else m

    def _on_service(self, m: dict, name: str) -> dict:
        """On a metered service whose models we do not choose: pick, per role, a model it offers. The examiner is
        never the builder's model. A substituted model gets no model-specific settings and, without a listed price,
        the conservative default price, so the budget still holds."""
        cat = catalog(m["base_url"], m["key"])
        if m["id"] in _NO_PARAMS:
            m["params"] = {}
        if not cat:
            return m
        prefer, offered = self.cfg.get("gateway_prefer") or {}, list(cat)
        large = choose("large", self.cfg["models"]["large"]["id"], offered, prefer)
        wanted = m["id"]
        m["id"] = large if name == "large" else choose(name, wanted, offered, prefer, avoid=large if name == "examiner" else "", fallback=large)
        if m["id"] != wanted:
            m["params"] = {}
            m.update(cat.get(m["id"]) or self.cfg.get("gateway_default_price") or {"in": 3.0, "out": 15.0})
        elif cat.get(m["id"]):
            m.update(cat[m["id"]])
        return m

    def _stop_if_killed(self) -> None:
        reason = self.killed()
        if reason:
            raise Killed(reason if isinstance(reason, str) else "kill switch is on")

    async def chat(self, stage: str, run: Meter, system: str, user: str, *, max_tokens: int = 6000, temperature: float = 0.2,
                   avoid: frozenset[str] | set[str] = frozenset()) -> str:
        """One answer from the route's model (`stage` is the route: the agent record's `model.route`), or a backup
        when it stops answering. Before every attempt the kill switch is read and the run reserves the attempt's worst
        case; either can stop the call before it is made. `avoid`: model ids not to ask this time unless no other is
        left."""
        self._stop_if_killed()
        chain = [self.model(stage)] + self.backups(stage)
        chain = [c for c in chain if c["id"] not in avoid] or chain
        at = next((i for i, c in enumerate(chain) if _DOWN.get(c["id"], 0) <= time.monotonic()), 0)   # skip a model seen down lately
        m, misses, tries = chain[at], 0, 0
        last: Exception | None = None
        give_up = time.monotonic() + 600          # keep retrying through a network drop or a rate limit for up to 10 minutes
        for attempt in range(40):
            if tries >= 4 and time.monotonic() > give_up:
                break
            tries += 1
            self._stop_if_killed()
            hold = run.reserve(worst_case_usd(m, system, user, max_tokens)) if hasattr(run, "reserve") else None
            t0 = time.monotonic()
            try:
                text, u, finish = await stream_chat(m, system, user, max_tokens, temperature)
                tin, tout = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
                cost = u.get("cost") if isinstance(u.get("cost"), (int, float)) else (tin * m.get("in", 0) + tout * m.get("out", 0)) / 1e6
                run.add(tin, tout, float(cost), model=m["id"], seconds=round(time.monotonic() - t0, 3))
                if not getattr(self, "quiet", False):           # each answer, one line (failures are always shown)
                    print(f"  model {stage} {m['id']}: {tin} in, {tout} out, {time.monotonic() - t0:.1f} s, {finish}",
                          flush=True)
                self.last_finish = finish
                self.last_model = m["id"]
                if at and m["id"] not in str(getattr(run, "model", "")):   # the ledger names the model that answered
                    run.model = f"{getattr(run, 'model', '')} (backup {m['id']}: {chain[0]['id']} was not answering)"
                if text.strip():
                    return text
                max_tokens = min(max_tokens * 2, 32000)      # a reasoning model can spend the whole allowance thinking
                raise RuntimeError(f"empty model answer (finish_reason={finish})")
            except Refused as e:
                said = str(e).lower()
                # a key refused (expired, revoked) is that service's, not every model's: the next model in the chain
                # answers. OpenRouter's key expired mid-run and the chain stopped short of NVIDIA's kimi (2026-12-25)
                if ("http 401" in said or "http 403" in said) and at + 1 < len(chain):
                    _DOWN[m["id"]] = time.monotonic() + KEY_DOWN_FOR
                    at, misses, tries = _after(chain, at), 0, 0
                    print(f"  model {stage}: {m['id']} refused our key ({said[:80]}); backup {chain[at]['id']}",
                          flush=True)
                    m, give_up = chain[at], time.monotonic() + 600
                    continue
                if ("http 400" in said or "http 422" in said) and attempt < 3:
                    if m.get("params"):                      # a service that does not know a model-specific setting
                        print(f"  model {stage} {m['id']}: settings {sorted(m['params'])} refused; again without them", flush=True)
                        _NO_PARAMS.add(m["id"])
                        m = {**m, "params": {}}
                        continue
                    if "token" in said and max_tokens > 8192:   # a model with a smaller output limit
                        max_tokens = 8192
                        continue
                raise
            except Exception as e:
                last = e
                print(f"  model {stage} {m['id']}: attempt {attempt + 1} failed after {time.monotonic() - t0:.1f} s: {str(e)[:160]}", flush=True)
                empty = "empty model answer" in str(e)
                misses = 0 if empty else misses + 1     # an empty answer is the model, not the service
                if at and empty and at + 1 < len(chain):  # a backup that spends its whole allowance thinking: the next backup
                    at, tries, max_tokens = at + 1, 0, max_tokens // 2
                    m, give_up = chain[at], time.monotonic() + 600
                    print(f"  model {stage}: backup {chain[at - 1]['id']} gave no answer; backup {m['id']}", flush=True)
                    continue
                if misses >= MISSES_BEFORE_BACKUP and at + 1 < len(chain):
                    _DOWN[m["id"]] = time.monotonic() + DOWN_FOR
                    at, misses, tries = _after(chain, at), 0, 0
                    m, give_up = chain[at], time.monotonic() + 600
                    print(f"  model {stage}: {chain[at - 1]['id']} is not answering; backup {m['id']} for the next {DOWN_FOR // 60} minutes", flush=True)
                    continue
                await asyncio.sleep(min(2 ** attempt, 20))
            finally:
                if hold is not None:
                    run.release(hold)
        raise RuntimeError(f"model call failed for route {stage}: {last}")

    async def chat_json(self, stage: str, run: Meter, system: str, user: str, *, wrap: str | None = None, **kw) -> dict:
        """A JSON object from the model. A bare list is accepted as the value of `wrap` (models often drop the outer object)."""
        err = ""
        for _ in range(3):
            text = await self.chat(stage, run, system, user + err, **kw)
            try:
                out = parse_json(text)
            except ValueError as e:
                err = f"\n\nYour last answer could not be parsed ({e}). Answer with valid JSON only."
                continue
            if isinstance(out, list) and wrap:
                return {wrap: out}
            if isinstance(out, dict):
                return out
            err = "\n\nYour last answer was not a JSON object. Answer with one JSON object as described."
        raise RuntimeError(f"route {stage}: model never returned a JSON object")


def _gateway(gw: dict) -> dict | None:
    """Sim Hours' model_gateway has no documented shape; accept the likely spellings."""
    if not gw:
        return None
    base = gw.get("openai_base_url") or gw.get("base_url") or (gw.get("openai") or {}).get("base_url") or gw.get("url")
    key = gw.get("api_key") or gw.get("key") or gw.get("token")
    return {"base_url": base, "key": key, "models": gw.get("models") if isinstance(gw.get("models"), dict) else {}} if base and key else None
