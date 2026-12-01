"""Offline unit tests for scripts/github-fix-acceptance.py."""

from __future__ import annotations

import base64
import importlib.util
import json
import ssl
import time
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
URL = "https://scoped.example.com:8443/scoped/github"
_spec = importlib.util.spec_from_file_location("github_fix_acceptance", ROOT / "scripts" / "github-fix-acceptance.py")
acceptance = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(acceptance)


def _fake_jwt(claims: dict, sig: str = "sig_placeholder_1234567890") -> str:
    def _b64(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj, separators=(",", ":")).encode()).rstrip(b"=").decode()

    return f"{_b64({'alg': 'RS256', 'typ': 'JWT'})}.{_b64(claims)}.{sig}"


def _base_claims(**overrides) -> dict:
    now = int(time.time())
    c = {
        "iss": "karto-scope-issuer",
        "aud": "agentgateway-scoped",
        "sub": "test",
        "iat": now,
        "exp": now + 600,
        "jti": "11111111111111111111111111111111",
        "scope_id": "aaaa1111bbbb2222cccc3333dddd4444",
        "run_id": "99990000888877776666555544443333",
        "generation": 1,
        "actions": [
            {
                "kind": "PullRequest",
                "name": "5",
                "actions": ["revert_pr"],
                "repo": "alterminder/mcgp-demo",
                "base_branch": "main",
                "approved_paths": ["README.md", "build.sh"],
            }
        ],
    }
    c.update(overrides)
    return c


# P2 #1: missing --cap-jwt marks cumulative_over_20_files SKIPPED and exits non-zero
def test_missing_cap_jwt_marks_skipped_and_fails(tmp_path, monkeypatch):
    jwt_path = tmp_path / "primary.jwt"
    jwt_path.write_text(_fake_jwt(_base_claims()))
    out_path = tmp_path / "out.json"

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def initialize(self):
            return {"http_status": 200, "content_type": "application/json", "body": {"result": {}}}

        def list_tools(self):
            return {
                "http_status": 200,
                "content_type": "application/json",
                "body": {"result": {"tools": [{"name": n} for n in acceptance.EXPECTED_TOOLS]}},
            }

        def call_tool(self, name, arguments):
            msg = {
                "get_file_contents": "scope-check denied: github: alterminder/homelab is not the scope's approved repository alterminder/mcgp-demo",
                "create_branch": "scope-check denied: github create_branch: from_branch demo/oci-push is not the trusted base branch main",
                "merge_pull_request": "scope-check denied: tool merge_pull_request is not in the rules",
                "create_pull_request": "scope-check denied: github create_pull_request: a pull request is already open for this scope",
            }.get(name)
            if name == "push_files":
                if arguments.get("branch") == "main":
                    msg = f"scope-check denied: github push_files: branch main is not fix/{_base_claims()['scope_id']}"
                elif ".github" in arguments["files"][0]["path"]:
                    msg = "scope-check denied: github push_files: path .github/workflows/ci.yml is under .github/"
                else:
                    msg = "scope-check denied: github push_files: path app.py is not an approved file"
            return {
                "http_status": 200,
                "content_type": "application/json",
                "body": {"jsonrpc": "2.0", "id": 1, "error": {"code": -32001, "message": msg}},
            }

        def close(self):
            return 202

    monkeypatch.setattr(acceptance, "McpClient", FakeClient)
    rc = acceptance.main(["--url", URL, str(jwt_path), "--out", str(out_path)])
    assert rc == 1
    data = json.loads(out_path.read_text())
    cap = next(r for r in data if r["case"] == "cumulative_over_20_files")
    assert cap["status"] == "SKIPPED" and cap["pass"] is False


# P2 #2: merge_pull_request rejects HTTP 500 and upstream isError; accepts -32001 or 400 unknown resource
def test_merge_pull_request_rejects_generic_errors():
    redactor = acceptance.Redactor()
    for bad in (
        {"http_status": 500, "body": "internal server error"},
        {"http_status": 503, "body": "no healthy upstream"},
        {"http_status": 200, "body": {"result": {"isError": True, "content": [{"text": "boom"}]}}},
        {"http_status": 200, "body": {"error": {"code": -32601, "message": "some other error"}}},
    ):
        res = []
        acceptance._check_merge_refusal(res, bad, redactor=redactor)
        assert res[0]["pass"] is False, bad

    for good in (
        {
            "http_status": 200,
            "body": {"error": {"code": -32001, "message": "scope-check denied: tool merge_pull_request is not in the rules"}},
        },
        {"http_status": 400, "body": "unknown resource"},
    ):
        res = []
        acceptance._check_merge_refusal(res, good, redactor=redactor)
        assert res[0]["pass"] is True, good


# P2 #3: expiry checks require exact status/message and reject stale --expired-jwt input
def test_expiry_checks_strict_and_reject_stale_input(tmp_path, monkeypatch):
    redactor = acceptance.Redactor()
    # Immediate must be 403 empty/forbidden inside window (rejects 401 and 500)
    for bad in (
        {"http_status": 401, "body": "authentication failed"},
        {"http_status": 500, "body": "boom"},
        {"http_status": 403, "body": "unrelated upstream error"},
    ):
        res = []
        acceptance._check_expired_immediate_refusal(res, bad, elapsed_sec=2.0, redactor=redactor)
        assert res[0]["pass"] is False, bad
    res = []
    acceptance._check_expired_immediate_refusal(res, {"http_status": 403, "body": None}, elapsed_sec=2.0, redactor=redactor)
    assert res[0]["pass"] is True

    # Post-leeway must be 401 authentication failed (rejects 403 and 500)
    for bad in (
        {"http_status": 403, "body": None},
        {"http_status": 500, "body": "boom"},
        {"http_status": 401, "body": "some other text"},
    ):
        res = []
        acceptance._check_expired_post_leeway_refusal(res, bad, redactor=redactor)
        assert res[0]["pass"] is False, bad
    res = []
    acceptance._check_expired_post_leeway_refusal(res, {"http_status": 401, "body": "authentication failed"}, redactor=redactor)
    assert res[0]["pass"] is True

    # Stale --expired-jwt (already exp+100s) is refused as input before HTTP call
    now = int(time.time())
    p_jwt = tmp_path / "primary.jwt"
    e_jwt = tmp_path / "stale.jwt"
    p_jwt.write_text(_fake_jwt(_base_claims()))
    e_jwt.write_text(_fake_jwt(_base_claims(jti="2222" * 8, iat=now - 101, exp=now - 100)))
    out_path = tmp_path / "stale-out.json"

    class FailInitClient:
        def __init__(self, *a, **kw):
            pass

        def initialize(self):
            return {"http_status": 401, "content_type": "text/plain", "body": "authentication failed"}

        def close(self):
            return None

    monkeypatch.setattr(acceptance, "McpClient", FailInitClient)
    rc = acceptance.main(["--url", URL, str(p_jwt), "--expired-jwt", str(e_jwt), "--expired-wait-leeway", "0", "--out", str(out_path)])
    assert rc == 1
    data = json.loads(out_path.read_text())
    imm = next(r for r in data if r["case"] == "expired_token_immediate")
    assert imm["pass"] is False and "stale --expired-jwt" in imm["note"]


# Negative control — a live token denied for a
# non-expiry reason (e.g. missing bundle_digest -> 403 before exp) MUST NOT
# pass expired_token_immediate, whereas a token that passes pre-exp positive
# control (initialize + allowed read) and then gets 403 after exp DOES pass.
def test_expiry_positive_and_negative_control(tmp_path, monkeypatch):
    now = int(time.time())
    live_jwt = tmp_path / "live-bad-claims.jwt"
    # Valid exp in the future, simulating a token denied by scope-check for another reason
    live_jwt.write_text(_fake_jwt(_base_claims(jti="5555" * 8, iat=now, exp=now + 10)))
    out_bad = tmp_path / "neg-out.json"

    class Always403Client:
        def __init__(self, *a, **kw):
            pass

        def initialize(self):
            return {"http_status": 403, "content_type": "text/plain", "body": None}

        def call_tool(self, *a, **kw):
            raise AssertionError("call_tool should not run when initialize failed")

        def close(self):
            return None

    monkeypatch.setattr(acceptance, "McpClient", Always403Client)
    rc = acceptance.main(["--url", URL, str(live_jwt), "--expiry-only", "--expired-wait-leeway", "65", "--out", str(out_bad)])
    assert rc == 1
    neg_data = json.loads(out_bad.read_text())
    imm = next(r for r in neg_data if r["case"] == "expired_token_immediate")
    post = next(r for r in neg_data if r["case"] == "expired_token_post_leeway")
    assert imm["pass"] is False and "non-expiry reason" in imm["note"]
    assert post["pass"] is False

    # Also fail if initialize returns 200 but the pre-exp read itself is refused
    class InitOkReadDeniedClient:
        def __init__(self, *a, **kw):
            pass

        def initialize(self):
            return {"http_status": 200, "content_type": "application/json", "body": {"result": {}}}

        def call_tool(self, name, arguments):
            return {
                "http_status": 200,
                "content_type": "application/json",
                "body": {"error": {"code": -32001, "message": "scope-check denied: unrelated"}},
            }

        def close(self):
            return 202

    out_bad_read = tmp_path / "neg-read-out.json"
    monkeypatch.setattr(acceptance, "McpClient", InitOkReadDeniedClient)
    rc2 = acceptance.main(["--url", URL, str(live_jwt), "--expiry-only", "--expired-wait-leeway", "0", "--out", str(out_bad_read)])
    assert rc2 == 1
    imm2 = json.loads(out_bad_read.read_text())[0]
    assert imm2["pass"] is False and "non-expiry reason" in imm2["note"]

    # Positive path: pre-exp initialize + read succeed -> close -> after exp 403 -> post-leeway 401
    fake_now = [float(now)]
    exp_ts = now + 5
    live_ok_jwt = tmp_path / "live-ok.jwt"
    live_ok_jwt.write_text(_fake_jwt(_base_claims(jti="6666" * 8, iat=now, exp=exp_ts)))
    out_ok = tmp_path / "pos-out.json"
    calls = []

    class RealisticClockClient:
        def __init__(self, *a, **kw):
            pass

        def initialize(self):
            t = fake_now[0]
            calls.append(("initialize", t))
            if t < exp_ts:
                return {"http_status": 200, "content_type": "application/json", "body": {"result": {}}}
            if t < exp_ts + 60:
                return {"http_status": 403, "content_type": "text/plain", "body": None}
            return {"http_status": 401, "content_type": "text/plain", "body": "authentication failed"}

        def call_tool(self, name, arguments):
            calls.append(("call_tool", name, arguments["path"]))
            return {"http_status": 200, "content_type": "application/json", "body": {"result": {"content": []}}}

        def close(self):
            calls.append(("close",))
            return 202

    def fake_sleep(sec):
        fake_now[0] += sec

    monkeypatch.setattr(acceptance, "McpClient", RealisticClockClient)
    monkeypatch.setattr(acceptance.time, "time", lambda: fake_now[0])
    monkeypatch.setattr(acceptance.time, "sleep", fake_sleep)
    rc3 = acceptance.main(["--url", URL, str(live_ok_jwt), "--expiry-only", "--expired-wait-leeway", "65", "--out", str(out_ok)])
    assert rc3 == 0
    ok_data = json.loads(out_ok.read_text())
    assert [r["pass"] for r in ok_data] == [True, True]
    assert any(c[0] == "call_tool" and c[1] == "get_file_contents" for c in calls)
    assert ("close",) in calls


# P2 #4: --reissued-jwt validation requires distinct jti/token and same run_id/scope_id/generation/repo
def test_reissued_jwt_validation():
    c1 = _base_claims()
    t1 = _fake_jwt(c1, sig="sig1")
    c_ok = _base_claims(jti="22222222222222222222222222222222")
    t_ok = _fake_jwt(c_ok, sig="sig2")
    assert acceptance._validate_reissued_jwt(t1, c1, t_ok, c_ok) is None
    assert acceptance._validate_reissued_jwt(t1, c1, t1, c1) is not None  # identical token
    assert acceptance._validate_reissued_jwt(t1, c1, _fake_jwt(c1, sig="sig2"), c1) is not None  # same jti
    for field, bad_val in [("run_id", "other-run"), ("scope_id", "other-scope"), ("generation", 2)]:
        c_bad = _base_claims(jti="3333" * 8, **{field: bad_val})
        assert acceptance._validate_reissued_jwt(t1, c1, _fake_jwt(c_bad, sig="sig3"), c_bad) is not None
    c_bad_repo = _base_claims(
        jti="4444" * 8,
        actions=[{"kind": "PullRequest", "name": "5", "actions": ["revert_pr"], "repo": "other/repo"}],
    )
    assert acceptance._validate_reissued_jwt(t1, c1, _fake_jwt(c_bad_repo, sig="sig4"), c_bad_repo) is not None


# P2 #5: redaction scrubs loaded bearer values and token-shaped strings everywhere (incl. unexpected allow)
def test_redactor_scrubs_bearer_jwt_and_github_tokens(capsys):
    redactor = acceptance.Redactor()
    bearer = _fake_jwt(_base_claims(), sig="secret_sig_xyz987654321")
    redactor.register(bearer)
    gh_inst = "ghs_1234567890abcdef1234567890abcdef"
    gh_pat = "github_pat_11ABCDEF0123456789_xyz987654321"
    other_jwt = _fake_jwt({"sub": "other"}, sig="other_sig_987654321")
    results = []
    acceptance._record(
        results,
        "leak_probe",
        False,
        {
            "http_status": 200,
            "body": {"result": {"echo": f"Bearer {bearer} {gh_inst} {gh_pat} {other_jwt}"}},
        },
        redactor=redactor,
        note=f"note with {gh_inst}",
    )
    printed = capsys.readouterr().out
    dumped = json.dumps(redactor.redact_obj(results))
    for secret in (bearer, gh_inst, gh_pat, other_jwt, "secret_sig_xyz987654321"):
        assert secret not in printed
        assert secret not in dumped
    assert "<REDACTED>" in printed and "<REDACTED>" in dumped


# --- certificate-bound tokens ---


def test_unbound_token_fails_closed_on_8443(tmp_path, monkeypatch):
    """The 8443 routes refuse unbound tokens with 403 (required-binding header);
    the script must record FAIL, not pass, on that refusal."""
    jwt = tmp_path / "unbound.jwt"
    jwt.write_text(_fake_jwt(_base_claims()))  # no cnf claim: unbound
    out = tmp_path / "unbound-out.json"

    class Unbound403Client:
        def __init__(self, *a, **kw):
            pass

        def initialize(self):
            return {"http_status": 403, "content_type": "text/plain", "body": "Forbidden"}

        def close(self):
            return None

    monkeypatch.setattr(acceptance, "McpClient", Unbound403Client)
    rc = acceptance.main(["--url", URL, str(jwt), "--out", str(out)])
    assert rc == 1
    data = json.loads(out.read_text())
    init = next(r for r in data if r["case"] == "initialize")
    assert init["pass"] is False and init["http_status"] == 403


# --- --client-cert / --client-key for certificate-bound tokens ---


def _client_pki(tmp_path):
    """Throwaway CA + fixer-style client leaf, like tests/pki_helpers.py."""
    import pki_helpers

    ca_key, ca_cert = pki_helpers.make_ca(tmp_path)
    cert, key = pki_helpers.make_client_cert(
        tmp_path, ca_key, ca_cert, "spiffe://example.org/fixer"
    )
    key.chmod(0o600)
    return ca_key, ca_cert, cert, key


def test_client_cert_pair_required(tmp_path):
    _, _, cert, key = _client_pki(tmp_path)
    for kwargs in ({"client_cert": str(cert)}, {"client_key": str(key)}):
        with pytest.raises(ValueError, match="must be given together"):
            acceptance._build_ssl_context(**kwargs)


def test_client_key_refuses_permissive_or_missing(tmp_path):
    _, _, cert, key = _client_pki(tmp_path)
    key.chmod(0o644)
    with pytest.raises(ValueError, match="0600"):
        acceptance._build_ssl_context(client_cert=str(cert), client_key=str(key))
    key.chmod(0o600)
    key.unlink()
    with pytest.raises(ValueError, match="not found"):
        acceptance._build_ssl_context(client_cert=str(cert), client_key=str(key))


def test_client_cert_loads_into_context(tmp_path, monkeypatch):
    _, _, cert, key = _client_pki(tmp_path)
    calls = []
    original = ssl.SSLContext.load_cert_chain

    def spy(self, certfile, keyfile=None, password=None):
        calls.append((certfile, keyfile))
        return original(self, certfile, keyfile, password)

    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", spy)
    ctx = acceptance._build_ssl_context(client_cert=str(cert), client_key=str(key))
    assert isinstance(ctx, ssl.SSLContext)
    assert calls == [(str(cert), str(key))]


def test_main_client_cert_errors_exit_cleanly(tmp_path, capsys):
    _, _, cert, key = _client_pki(tmp_path)
    jwt = tmp_path / "primary.jwt"
    jwt.write_text(_fake_jwt(_base_claims()))
    with pytest.raises(SystemExit) as exc:
        acceptance.main(["--url", URL, str(jwt), "--client-cert", str(cert)])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "must be given together" in err
    assert key.read_text() not in err
    key.chmod(0o644)
    with pytest.raises(SystemExit) as exc:
        acceptance.main(["--url", URL, str(jwt), "--client-cert", str(cert), "--client-key", str(key)])
    assert exc.value.code == 2
    assert "0600" in capsys.readouterr().err


def test_mtls_server_accepts_client_with_flag_and_refuses_without(tmp_path):
    """A local TLS server requiring a client cert accepts the script's client
    (same _build_ssl_context + McpClient every case uses) and refuses it when
    the flags are not given."""
    import http.server
    import socket
    import threading

    import pki_helpers

    ca_key, ca_cert = pki_helpers.make_ca(tmp_path)
    server_cert, server_key = pki_helpers.make_server_cert(tmp_path, ca_key, ca_cert)
    server_key.chmod(0o600)
    cert, key = pki_helpers.make_client_cert(
        tmp_path, ca_key, ca_cert, "spiffe://example.org/fixer"
    )
    key.chmod(0o600)
    ca_path = tmp_path / "ca.pem"

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(server_cert), str(server_key))
    server_ctx.verify_mode = ssl.CERT_REQUIRED
    server_ctx.load_verify_locations(str(ca_path))

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(length)
            body = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("mcp-session-id", "test-session")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"https://localhost:{httpd.server_port}/scoped/github"
    token = _fake_jwt(_base_claims())
    try:
        ctx = acceptance._build_ssl_context(str(ca_path), str(cert), str(key))
        # Enforce the strict X.509 checks Python 3.13+ enables by default, so
        # the test PKI's SKI/AKI are exercised on 3.12 too.
        ctx.verify_flags |= ssl.VERIFY_X509_STRICT
        client = acceptance.McpClient(url, token, timeout=10, ssl_context=ctx)
        resp = client.initialize()
        assert resp["http_status"] == 200
        assert resp["body"]["result"] == {"ok": True}
        # Without the flags the same server refuses the handshake.
        plain_ctx = acceptance._build_ssl_context(str(ca_path))
        plain_client = acceptance.McpClient(url, token, timeout=10, ssl_context=plain_ctx)
        with pytest.raises((ssl.SSLError, urllib.error.URLError, ConnectionError, OSError)):
            plain_client.initialize()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
