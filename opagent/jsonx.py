"""Reading JSON out of a model's answer.

From Week 2 (delivery-harness@e1e8859, harness/kit/__init__.py: parse_json, _strip_comments), unchanged."""
from __future__ import annotations

import json
from typing import Any


def parse_json(text: str) -> Any:
    """The first JSON value in a model's answer, tolerating code fences and prose around it."""
    text = text.strip()
    if "```" in text:
        parts = text.split("```")
        text = max(parts[1::2], key=len) if len(parts) > 2 else text
        text = text.split("\n", 1)[1] if text[:4].lower().startswith("json") else text
    dec = json.JSONDecoder()
    attempts = (text, _strip_comments(text))               # some models write // comments or trailing commas in JSON
    for attempt in attempts:                               # the outermost value first, so a broken outer object is not
        starts = [i for i in (attempt.find("{"), attempt.find("[")) if i >= 0]   # mistaken for its first inner one
        if starts:
            try:
                return dec.raw_decode(attempt[min(starts):])[0]
            except ValueError:
                pass
    for attempt in attempts:
        for i, ch in enumerate(attempt):
            if ch in "{[":
                try:
                    return dec.raw_decode(attempt[i:])[0]
                except ValueError:
                    continue
    raise ValueError("no JSON in model answer")


def _strip_comments(text: str) -> str:
    """JSON with // comments and trailing commas removed, leaving everything inside strings alone."""
    out, i, in_str = [], 0, False
    while i < len(text):
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < len(text):
                out.append(text[i + 1]); i += 1
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True; out.append(ch)
        elif text.startswith("//", i):
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        elif ch in "}]":
            while out and out[-1] in " \t\r\n":
                out.pop()
            if out and out[-1] == ",":
                out.pop()
            out.append(ch)
        else:
            out.append(ch)
        i += 1
    return "".join(out)

