"""Shipped code and docs carry no internal tracker IDs, team names or project phases.

`homelab` and `mcgp` are not listed: they name a replay scenario and frozen fixture data.
"""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN = re.compile(
    r"\bCB-\d+"  # internal ticket IDs
    r"|\bKodbot\b|\bInfisical\b"  # the authors' own agent and secret manager
    r"|\bjudges?\b|judge route|judge-facing"  # hackathon wording
    r"|\b[Pp]hase[- ][0-9]\b"  # internal project phases
    r"|[Hh]omelab #\d+",  # internal pull request numbers
)
SCANNED = ("src", "docs", "examples", "contrib", "scripts", "tests", "README.md", "SECURITY.md",
           "CONTRIBUTING.md", "proxy.yaml", "proxy.live.example.yaml", "compose")
SKIPPED = ("tests/data/", "tests/test_no_internal_names.py")
TEXT = (".py", ".md", ".html", ".yaml", ".yml", ".toml", ".svg", ".sh")


def test_no_internal_names():
    files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", *SCANNED],
                           cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    hits = [
        f"{name}:{number}: {match.group()}"
        for name in files if name.endswith(TEXT) and not name.startswith(SKIPPED) and (ROOT / name).is_file()
        for number, line in enumerate((ROOT / name).read_text(encoding="utf-8").splitlines(), 1)
        for match in [FORBIDDEN.search(line)] if match
    ]
    assert not hits, "\n".join(hits)
