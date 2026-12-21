"""Every evidence source in the product registry must exist at its commit, and the commit must be on the public remote.

    uv run python scripts/check_evidence.py            # exit 1 on any missing source
    WEEK2_REPO=/path/to/delivery-harness uv run python scripts/check_evidence.py

Sources are checked in a local clone of each source repository: `WEEK2_REPO` for kidus888/delivery-harness (default
~/Projects/trp2-delivery-harness). A source in a repository with no local clone is reported, not passed."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from opagent import registry  # noqa: E402

CLONES = {"kidus888/delivery-harness": Path(os.environ.get("WEEK2_REPO", Path.home() / "Projects" / "trp2-delivery-harness"))}


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def check(seed: registry.Seed) -> list[str]:
    out, pushed = [], {}
    for pid, item, s in registry.sources(seed):
        clone = CLONES.get(s["repo"])
        where = f"{pid} {item}: {s['repo']}@{s['commit']}:{s['path']}"
        if clone is None or not (clone / ".git").exists():
            out.append(f"{where}: no local clone of {s['repo']} to check against")
            continue
        if git(clone, "cat-file", "-e", f"{s['commit']}:{s['path'].rstrip('/')}").returncode != 0:
            out.append(f"{where}: not in that commit")
        key = (s["repo"], s["commit"])
        if key not in pushed:                    # readers follow the links on GitHub: the commit must be pushed
            r = git(clone, "branch", "-r", "--contains", s["commit"])
            pushed[key] = r.returncode == 0 and bool(r.stdout.strip())
        if not pushed[key]:
            out.append(f"{where}: commit {s['commit']} is not on any remote branch, so the link would not open")
    return out


def main() -> int:
    seed = registry.load()
    bad = registry.problems(seed) or check(seed)
    for line in bad:
        print(line)
    n = len(registry.sources(seed))
    print(f"{n} sources checked: {'all present' if not bad else f'{len(bad)} problems'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
