"""The committed sample export matches its digest and opens read-only."""

from __future__ import annotations

import hashlib
from pathlib import Path

import relate

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "samples" / "incident_path.rl"


def test_sample_digest_matches_sha256sums():
    line = (ROOT / "samples" / "SHA256SUMS").read_text().strip()
    digest, name = line.split()
    assert name == "incident_path.rl"
    assert hashlib.sha256(SAMPLE.read_bytes()).hexdigest() == digest


def test_sample_opens_read_only_with_the_incident_path():
    db = relate.connect(str(SAMPLE), read_only=True)
    try:
        rows = db.execute(
            "MATCH p = shortestPath((a:Alert)-[*]-(b:PullRequest)) "
            "RETURN [n IN nodes(p) | labels(n)[0]] AS labels"
        ).fetchall()
        assert rows[0]["labels"] == [
            "Alert",
            "Pod",
            "ImageTag",
            "Commit",
            "PullRequest",
        ]
        meta = db.execute(
            "MATCH (m:LedgerMeta) RETURN m.schema_version AS v"
        ).fetchall()
        assert meta == [{"v": 1}]
    finally:
        db.close()