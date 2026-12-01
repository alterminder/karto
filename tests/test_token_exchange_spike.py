"""Token-exchange spike: the pinned agentgateway v1.7.0 exchanges the scope JWT (RFC 8693)
at a stub /token issuer and injects only the exchanged token upstream.
Runs examples/scoped-gateway/token_exchange_spike.py; skipped unless
AGENTGATEWAY_BINARY points at the pinned v1.7.0 binary, like the other
runtime tests. The spike runs in its own process group so a pytest timeout
kills the gateway and stub too, not just the spike runner."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_oauth_token_exchange_spike(tmp_path):
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")
    report = tmp_path / "report.json"
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "examples" / "scoped-gateway" / "token_exchange_spike.py"),
         "--binary", binary, "--report", str(report)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=300)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)  # the whole group: spike, gateway, stub
        out, err = proc.communicate()
        pytest.fail(f"spike timed out; process group killed\n{out}\n{err}")
    assert proc.returncode == 0, out + err
    data = json.loads(report.read_text())
    assert data["version"] == "1.7.0"
    assert all(data["checks"].values()), data["checks"]
    # The gateway authenticated with a signed RFC 7523 assertion, not a secret.
    assert data["assertion_claims"]["iss"] == data["assertion_claims"]["sub"] == "agentgateway-fixer"
    assert data["exchange_form"]["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
    assert "client_secret" not in data["exchange_form"]
    # The expression source read the scope JWT after jwtAuth stripped Authorization.
    assert data["config"]["routes"][0]["policies"]["backendAuth"]["oauthTokenExchange"]["subjectToken"]["source"] == {
        "expression": "jwt.rawToken.unredacted()"
    }