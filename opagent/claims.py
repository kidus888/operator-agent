"""R5 and R6 in a message's own words: the figures and commercial terms it states, and whether the product's evidence
backs what it says.

An outbound message carries `claims: [claim_id]`, the evidence entries it relies on. Before it can go anywhere:
1. every cited id must be an evidence entry of the current product version;
2. no internal id (claim, limit or objection) may appear in the body;
3. every figure must come from the registry. A money amount must be one of the product's prices, and a percentage off
   must be an approved discount (R5). Any other number or percentage must appear in a cited claim, a limit, the
   offer, or be a call length the owner allows (R6);
4. a small model reads the body against the cited claims and lists any statement about the service they do not
   support (`model_check`). If it cannot run, the message goes to the owner rather than out.
Checks 1 to 3 are deterministic and run inside `policy.decide`; check 4 is the one model call, run by the executor
before a message is queued (T8). `terms` finds what makes a message a price message, which always waits for the owner.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .llm import BudgetExceeded, Killed

WORDS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                    "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}
WORDS.update(thirty=30, forty=40, fifty=50, sixty=60, seventy=70, eighty=80, ninety=90, hundred=100)
COUNTED = {w: v for w, v in WORDS.items() if v >= 2}      # "one" and "zero" are too common in plain speech to be figures

MONEY = re.compile(r"(?:US\$|\$|€|£|\b(?:USD|EUR|GBP)\s?)\s?(\d[\d,]*(?:\.\d+)?)\s?([kK]\b)?"
                   r"|\b(\d[\d,]*(?:\.\d+)?)\s?([kK])?\s?(?:USD|EUR|GBP|dollars?|euros?|pounds?)\b")
PERCENT = re.compile(r"\b(\d+(?:\.\d+)?)\s?(?:%|percent\b|per cent\b)")
MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
TIME_OR_DATE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:T[\d:.]+Z?)?|\b\d{1,2}:\d{2}\b"                    # ISO dates, 14:00
    r"|\b" + MONTHS + r"\s+\d{1,2}(?:st|nd|rd|th)?\b"                              # December 29, Dec 29th
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?" + MONTHS + r"(?![a-z])"            # 29 December, 29th of Dec
    r"|\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b"                                            # 29/12, 12/29/2026
    r"|\b\d{1,2}(?::\d{2})?\s?(?:am|pm|a\.m\.|p\.m\.)(?![a-z])"                   # 2pm, 10:30 am
    r"|\b(?:UTC|GMT)\s?[+-]\s?\d{1,2}(?::?\d{2})?\b|(?<![\w])[+-]\d{2}:?\d{2}\b",   # UTC+3, GMT+03:00, +03:00
    re.I)
NUMBER = re.compile(r"(?<![\w.,$])\d+(?:[.,]\d+)*(?![\w%])")
WORD_NUMBER = re.compile(r"\b(" + "|".join(sorted(COUNTED, key=len, reverse=True)) + r")\b", re.I)
DISCOUNT_NEAR = re.compile(r"^.{0,12}\b(off|discount\w*|cheaper|reduction|saving)\b|\bdiscount\w*\b.{0,12}$", re.I)
MINUTES = re.compile(r"^\s?-?\s?minutes?\b", re.I)
LIST_MARKER = re.compile(r"(?m)^[ \t]*(\d{1,2})[.)][ \t]")
EVERY_WORD = re.compile(r"\b(" + "|".join(sorted(WORDS, key=len, reverse=True)) + r")\b", re.I)
TERM_WORDS = re.compile(
    r"\b(discount(?:s|ed)?|pric(?:e|es|ed|ing)|fees?|invoic(?:e|es|ed|ing)|waiv(?:e|ed|er|ing)|"
    r"free\b|at no (?:cost|charge)|no charge|costs? nothing|complimentary|on the house|credits?|"
    r"payment terms?|billed|billing|per accepted change|pilot terms?|dollars?|euros?|pounds?|cents?)\b", re.I)


@dataclass(frozen=True)
class Figure:
    kind: str            # money | percent | number
    value: float
    text: str
    start: int
    discount: bool = False
    minutes: bool = False


@dataclass(frozen=True)
class Problem:
    rule: str            # R5 (prices, discounts) or R6 (claims and their evidence)
    text: str

    def __contains__(self, s: str) -> bool:
        return s in self.text

    def __str__(self) -> str:
        return f"{self.rule}: {self.text}"


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def figures(text: str) -> list[Figure]:
    """Money, percentages and other numbers in `text`, in order. Times of day and dates are not figures."""
    out, taken = [], []

    def free(a, b):
        return not any(a < y and x < b for x, y in taken)
    for m in TIME_OR_DATE.finditer(text):
        taken.append(m.span())
    for m in LIST_MARKER.finditer(text):            # "1. Your rules are traced": a list's numbering, not a figure
        taken.append(m.span(1))
    for m in MONEY.finditer(text):
        digits, k = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        out.append(Figure("money", _num(digits) * (1000 if k else 1), m.group(0).strip(), m.start()))
        taken.append(m.span())
    for m in PERCENT.finditer(text):
        if free(*m.span()):
            after, before = text[m.end():m.end() + 14], text[max(0, m.start() - 14):m.start()]
            discount = bool(DISCOUNT_NEAR.search(after) or DISCOUNT_NEAR.search(before))
            out.append(Figure("percent", _num(m.group(1)), m.group(0), m.start(), discount=discount))
            taken.append(m.span())
    for m in NUMBER.finditer(text):
        if free(*m.span()):
            value = _num(m.group(0))
            if 1990 <= value <= 2100 and "." not in m.group(0):        # a year
                continue
            out.append(Figure("number", value, m.group(0), m.start(), minutes=bool(MINUTES.match(text[m.end():]))))
    for m in WORD_NUMBER.finditer(text):
        if free(*m.span()):
            out.append(Figure("number", float(COUNTED[m.group(1).lower()]), m.group(0), m.start(),
                              minutes=bool(MINUTES.match(text[m.end():]))))
    return sorted(out, key=lambda f: f.start)


# "Free" about time is not a term: "I'm free on Tuesday", "a free slot". Found on a real model (2026-12-21).
# Only phrases plainly about time are exempt: a false alarm costs one approval, a miss lets a term through unseen.
AVAILABLE = re.compile(r"\b(?:I'?m|I am|are you|you'?re|we'?re|we are|they'?re|feel)\s+free\b"
                       r"|\bfree\s+(?:slots?|times?|on|at|tomorrow|today|next week|monday|tuesday|wednesday|thursday|"
                       r"friday|morning|afternoon|evening)\b", re.I)


def terms(text: str) -> list[str]:
    """What makes this a message that states a price, a discount or a commercial term (R5): every money amount, every
    percentage off, and the commercial words. Empty for a message with none."""
    found = [f.text for f in figures(text) if f.kind == "money" or (f.kind == "percent" and f.discount)]
    plain = AVAILABLE.sub(lambda m: " " * len(m.group(0)), text)
    return found + [m.group(0).lower() for m in TERM_WORDS.finditer(plain)]


def _numbers_in(text: str) -> set[float]:
    """The figures a source states, read the same way as a message (so a date's parts are not figures), and with "one"
    read as 1 too: the evidence's "one to two hours" backs a message's "1-2 hours" (real run, 2026-12-23). A message's
    own "one" is still not a figure."""
    return ({f.value for f in figures(text) if f.kind in ("number", "percent")}
            | {float(WORDS[m.group(1).lower()]) for m in EVERY_WORD.finditer(text)})


def prices(product: dict) -> list[float]:
    o = product["offer"]
    pilot = o.get("pilot") or {}
    return [float(x) for x in (o["price"], pilot.get("price_per_unit"), pilot.get("max_total")) if x is not None]


def check(body: str, claim_ids: list[str], product: dict, owner: dict, theirs: str = "") -> list[Problem]:
    """Checks 1 to 3 above. An empty list means the body states nothing the registry does not back. `theirs`: what the
    reader told us and the directory says of them; a plain number from it is their own figure said back to them (the
    "57 features queued" they wrote), not a claim about the product. Money and percentages never come from it."""
    pid = f"{product['id']} v{product['version']}"
    evidence = {e["claim_id"]: e for e in product["evidence"]}
    evidence.update({lim["limit_id"]: lim for lim in product["limits"]})      # stating a limit is citing it too
    out = [Problem("R6", f"unknown claim {c}: {pid} has no such claim or limit") for c in claim_ids if c not in evidence]
    internal = set(evidence) | {o["id"] for o in product["objections"]}
    out += [Problem("R6", f"internal id {i} in the body: cite it in claims, never in the text")
            for i in sorted(internal) if re.search(rf"(?<![\w-]){re.escape(i)}(?![\w-])", body)]
    cited = " ".join(evidence[c]["text"] for c in claim_ids if c in evidence)
    o = product["offer"]
    offer_text = " ".join(str(x) for x in (o.get("unit_definition", ""), (o.get("pilot") or {}).get("terms", ""),
                                           product.get("capacity", {}).get("lead_time", "")))
    allowed = (_numbers_in(cited) | _numbers_in(" ".join(lim["text"] for lim in product["limits"]))
               | _numbers_in(offer_text) | {float(v) for v in (o.get("pilot") or {}).values() if isinstance(v, (int, float))}
               | {float(v) for v in product["delivery_channel"].get("settings", {}).values() if isinstance(v, (int, float))}
               | {f.value for f in figures(theirs) if f.kind == "number"})
    money_ok = prices(product)
    discounts = {float(d["percent"]) for d in o.get("approved_discounts") or []}
    call = float(owner.get("availability", {}).get("call_minutes", 30))
    for f in figures(body):
        if f.kind == "money" and f.value not in money_ok:
            shown = ", ".join(f"${v:,.0f}" for v in dict.fromkeys(money_ok))
            out.append(Problem("R5", f"{f.text} is not a price of {pid} (its prices: {shown})"))
        elif f.kind == "percent" and f.discount and f.value not in discounts:
            out.append(Problem("R5", f"{f.text} is not an approved discount of {pid}"
                                     f" (approved: {', '.join(f'{d:g}%' for d in sorted(discounts)) or 'none'})"))
        elif f.kind == "percent" and not f.discount and f.value not in _numbers_in(cited):
            out.append(Problem("R6", f"{f.text} is not in the cited claims"))
        elif f.kind == "number" and f.minutes:
            if f.value > call and f.value not in allowed:
                out.append(Problem("R6", f"{f.text} minutes is longer than the owner's {call:g}-minute calls"))
        elif f.kind == "number" and f.value not in allowed:
            out.append(Problem("R6", f"{f.text} is not in the cited claims or the offer"))
    return out


CHECK_SYSTEM = """You check a sales message against the only claims it may make about a service.
List every statement in the message about what the service does, has done, or will do, that the claims and limits
below do not support. Questions, greetings, the reader's own situation, the signature and offers to talk are not
statements about the service. Answer with JSON only: {"unsupported": ["the statement, quoted", ...]}"""


async def model_check(models, run, body: str, claim_ids: list[str], product: dict) -> list[str]:
    """Check 4: statements about the service that the cited claims do not support, by the small model. If the model
    cannot answer, one problem says so, so the message goes to the owner instead of out."""
    evidence = {e["claim_id"]: e for e in product["evidence"]}
    listed = "\n".join(f"- {c}: {evidence[c]['text']}" for c in claim_ids if c in evidence) or "- (none cited)"
    limits = "\n".join(f"- {lim['text']}" for lim in product["limits"])
    user = f"Claims the message cites:\n{listed}\n\nWhat the service does not do:\n{limits}\n\nMessage:\n{body}"
    try:
        out = await models.chat_json("small", run, CHECK_SYSTEM, user, max_tokens=800)
    except (Killed, BudgetExceeded):
        raise
    except Exception as e:
        return [f"the claims could not be checked by the model ({type(e).__name__}): send to the owner"]
    found = out.get("unsupported")
    if not isinstance(found, list):
        return ["the claims could not be checked by the model (no list in its answer): send to the owner"]
    return [f"not backed by the cited claims: {str(s).strip()}" for s in found if str(s).strip()]
