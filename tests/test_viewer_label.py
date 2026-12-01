"""The answer label in the viewer: the page's own pure block, run in Node
(no browser dependency; skipped without Node).

A partial answer is labelled "partial: stops at <missing record>" wherever it
appears: the answer panel badge, the Incidents tab answers and the lane.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "src/karto/viewer_page.html"

_HARNESS = r"""
const src = require("fs").readFileSync(0, "utf8");
const api = new Function(src + "\nreturn {answerLabel, pathSets};")();
const partial = {
  found: false,
  partial: true,
  missing: {record: "Commit 40c4770\u2026"},
  nodes: [{type: "Pod", key: "shop/payments-9a1b"}, {type: "ImageTag", key: "40c4770202821f32b6da336e22f1dfb6263e542f"}],
  hops: [{edge_type: "RUNS_IMAGE", from: {type: "Pod", key: "shop/payments-9a1b"}, to: {type: "ImageTag", key: "40c4770202821f32b6da336e22f1dfb6263e542f"}}],
};
const out = {
  found: api.answerLabel({found: true}),
  partial: api.answerLabel(partial),
  partialNoMissing: api.answerLabel({partial: true}),
  noPath: api.answerLabel({found: false}),
  none: api.answerLabel(null),
  partialLane: api.pathSets(partial).nodes.size,
  noPathLane: api.pathSets({found: false, nodes: partial.nodes, hops: partial.hops}).nodes.size,
};
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_partial_answer_is_labelled_stops_at_the_missing_record():
    page = PAGE.read_text(encoding="utf-8")
    block = page[
        page.index("  function nodeId(node)") : page.index("  function typeColor(label)")
    ]
    result = subprocess.run(
        ["node", "-e", _HARNESS],
        input=block,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["found"] == "path found"
    assert out["partial"] == "partial: stops at Commit 40c4770\u2026"
    assert out["partialNoMissing"] == "partial: stops at a missing record"
    assert out["noPath"] == "no path" and out["none"] == ""
    # A partial chain fills the answer lane; a plain no-path answer does not.
    assert out["partialLane"] == 2 and out["noPathLane"] == 0
