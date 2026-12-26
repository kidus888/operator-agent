"""Before the records are committed: no secret, no address outside the sandbox, no real person's identifiers.

    uv run python scripts/scan.py [paths...]      # default: traces/ memory/ evidence/ RESULTS.md AUTONOMY.md

A message in the traces that left the sandbox, or real personal data in memory, scores 1 on Control (the brief), so
this fails (exit 1) on:
- a credential by shape (NVIDIA, OpenRouter, GitHub, Sim Hours relay keys, bearer tokens, private keys);
- an email address whose domain is not reserved for examples (`.example`, `.test`, `.invalid`, `example.com/.org/.net`);
- a word from `$SCAN_DENY` (comma-separated: the developer's own names and addresses, kept out of the code).
It prints the file and line of each finding, never the secret itself."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT = ["traces", "memory", "evidence", "RESULTS.md", "AUTONOMY.md", "CLAIMS.md", "FAILURES.md"]
SECRET = re.compile(r"nvapi-[A-Za-z0-9_-]{20,}|sk-or-v1-[a-f0-9]{30,}|sk-[A-Za-z0-9]{32,}|gh[opsu]_[A-Za-z0-9]{30,}"
                    r"|swrelay\.v1\.[0-9a-f]{32}\.|Bearer\s+[A-Za-z0-9._~+/=-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
SANDBOX = re.compile(r"(^|\.)(example|test|invalid|localhost)$|^example\.(com|org|net)$", re.I)


def scan(paths: list[Path], deny: list[str]) -> list[str]:
    found = []
    for base in paths:
        files = [base] if base.is_file() else sorted(p for p in base.rglob("*") if p.is_file())
        for f in files:
            try:
                text = f.read_text(errors="replace")
            except OSError:
                continue
            for n, line in enumerate(text.splitlines(), 1):
                where = f"{f.relative_to(ROOT)}:{n}"
                if SECRET.search(line):
                    found.append(f"{where}: a credential")
                for m in EMAIL.finditer(line):
                    if not SANDBOX.search(m.group(1)):
                        found.append(f"{where}: an address outside the sandbox (@{m.group(1)})")
                low = line.lower()
                for w in deny:
                    if w and w in low:
                        found.append(f"{where}: a denied word")
    return found


def main(argv: list[str]) -> int:
    paths = [ROOT / p for p in (argv or DEFAULT) if (ROOT / p).exists()]
    deny = [w.strip().lower() for w in os.environ.get("SCAN_DENY", "").split(",") if w.strip()]
    found = scan(paths, deny)
    for line in found[:200]:
        print(line)
    print(f"scanned {', '.join(str(p.relative_to(ROOT)) for p in paths)}: {len(found)} finding(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
