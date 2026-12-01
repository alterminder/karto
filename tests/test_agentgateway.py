import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("system,machine", [("Darwin", "arm64"), ("Linux", "x86_64"), ("Linux", "aarch64")])
def test_download_rejects_replaced_artifact_even_with_matching_release_checksum(tmp_path, monkeypatch, system, machine):
    import hashlib
    import io
    import runpy

    download = runpy.run_path(str(ROOT / "examples/agentgateway/run.py"))["download"]
    artifact = b"substituted release binary"
    checksum = hashlib.sha256(artifact).hexdigest().encode()
    monkeypatch.setattr(download.__globals__["platform"], "system", lambda: system)
    monkeypatch.setattr(download.__globals__["platform"], "machine", lambda: machine)
    monkeypatch.setitem(download.__globals__, "urlopen", lambda url, timeout: io.BytesIO(checksum if url.endswith(".sha256") else artifact))
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        download(tmp_path)
    assert not list(tmp_path.iterdir())


def test_pinned_agentgateway_replay_contract(tmp_path):
    binary = os.environ.get("AGENTGATEWAY_BINARY") or shutil.which("agentgateway")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")
    report = tmp_path / "report.json"
    result = subprocess.run(
        [sys.executable, str(ROOT / "examples/agentgateway/run.py"), "--binary", binary,
         "--report", str(report)], capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(report.read_text())
    assert data["version"] == "1.7.0"
    assert data["paths_found"] == 3 and data["graph_matches_direct"]
    assert data["annotations_preserved"] and data["unauthenticated_denied"]
    assert data["gateway_write_denied"] and data["proxy_write_denied"]
