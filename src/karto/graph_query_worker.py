from __future__ import annotations

import json
import math
import shutil
import sys
from pathlib import Path
from typing import Any

import relate

try:
    import resource
except ImportError:
    resource = None

from .graph import preflight_query_type
from .graph_query import (
    MAX_ROWS,
    GraphQueryError,
    bare_cypher,
    refuse_non_reads,
    scrub_rows,
)

MAX_TIMEOUT = 3600.0


def bound_cpu(timeout: float) -> None:
    """Cap this worker's CPU at ``ceil(timeout) + 1`` seconds (soft and hard
    equal), so a worker orphaned by a killed parent dies at the limit: the
    default SIGXCPU action terminates even mid-native-call. No Python
    handler: it could only run between bytecodes, which would delay the kill
    until relate's native statement returns."""
    if resource is None:
        return
    budget = math.ceil(timeout) + 1
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (budget, budget))
    except (OSError, ValueError):
        pass


def run(db: relate.Connection, query: str, params: dict[str, Any]) -> dict[str, Any]:
    refuse_non_reads(bare_cypher(query))
    planned = preflight_query_type(db, query, params)
    if planned != "r":
        raise GraphQueryError("not a read")
    cursor = db.execute(query, dict(params))
    rows: list[dict[str, Any]] = []
    while len(rows) < MAX_ROWS:
        batch = cursor.fetchmany(MAX_ROWS - len(rows))
        if not batch:
            break
        rows.extend(dict(row) for row in batch)
    truncated = False
    if len(rows) >= MAX_ROWS:
        truncated = cursor.fetchone() is not None
    return {"rows": scrub_rows(rows), "row_count": len(rows), "truncated": truncated}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        return 2
    staging = Path(args[0]).parent
    out: dict[str, Any] = {"error": "failed"}
    try:
        request = json.loads(sys.stdin.read())
        query = request.get("query")
        params = request.get("params") or {}
        timeout = request.get("timeout")
        if not isinstance(query, str) or not query.strip():
            raise GraphQueryError("bad request")
        if not isinstance(params, dict):
            raise GraphQueryError("bad request")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not 0 < timeout <= MAX_TIMEOUT
        ):
            raise GraphQueryError("bad request")
        bound_cpu(float(timeout))
        db = relate.connect(args[0], read_only=True)
        # Relate 1.4.0 cancels a statement still running past this budget and
        # raises OperationalError(kind="StatementTimeout"); the parent's kill
        # and the CPU limit above remain the backstops.
        db.statement_timeout = float(timeout)
        # The read-only open loaded the store once; the open handle keeps it
        # alive after the unlink. Delete now — before the query runs — so no
        # death (timeout, CPU limit, kill) can leave an evidence copy behind.
        shutil.rmtree(staging, ignore_errors=True)
        try:
            out = run(db, query, params)
        finally:
            db.close()
    except relate.OperationalError as exc:
        out = {
            "error": "timeout"
            if getattr(exc, "kind", None) == "StatementTimeout"
            else "failed"
        }
    except BaseException:
        out = {"error": "failed"}
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
