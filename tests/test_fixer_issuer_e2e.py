"""Fixer issuer token exchange end-to-end: the pinned agentgateway v1.7.0 exchanges a scope JWT at
the real fixer issuer (contrib/fixer-issuer/server.py, RFC 8693 +
privateKeyJwt) and the stub GitHub upstream sees ONLY the minted installation
token — never the scope JWT. The GitHub boundary is a stub, so no real GitHub
calls are made. Skipped unless AGENTGATEWAY_BINARY points at the pinned v1.7.0
binary, like the other runtime tests. Reuses the token-exchange spike's recording proxy
and process stack so containment is measured at the HTTP boundary."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from karto.scope_issuer import keygen

from test_fixer_issuer import AUD, CLIENT_ID, ISS, REVERT_ENTRY, StubGitHub, server

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("token_exchange_spike", ROOT / "examples" / "scoped-gateway" / "token_exchange_spike.py")
spike = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(spike)


def _approved_repo(claims):
    for entry in claims.get("actions") or []:
        if entry.get("kind") in ("Commit", "PullRequest") and "revert_pr" in (entry.get("actions") or []):
            repo = entry.get("repo")
            if isinstance(repo, str) and repo:
                return repo
    return None


def _checker(scope_pub, decisions):
    """extAuthz sidecar: re-verify the forwarded scope JWT and allow the read
    tool only on the scope's approved repository (from the signed action)."""

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def decide(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            raw = self.headers.get("x-scope-token", "")
            verdict = 403
            try:
                claims = jwt.decode(raw, scope_pub, algorithms=["ES256"], audience=AUD, issuer=ISS, leeway=0)
                if self.command in ("GET", "DELETE"):
                    verdict = 403 if body else 200
                else:
                    rpc = json.loads(body) if body else {}
                    method = rpc.get("method")
                    if method in spike.SAFE_METHODS or str(method or "").startswith("notifications/"):
                        verdict = 200
                    elif method == "tools/call":
                        params = rpc.get("params") or {}
                        args = params.get("arguments") or {}
                        if params.get("name") == "github_get_file_contents" \
                                and f"{args.get('owner')}/{args.get('repo')}" == _approved_repo(claims):
                            verdict = 200
            except Exception:
                verdict = 403
            decisions.append(verdict)
            self.send_response(verdict)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET = do_DELETE = decide

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_gateway_exchanges_scope_jwt_at_fixer_issuer(tmp_path):
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")
    version = json.loads(subprocess.check_output([binary, "--version"], text=True))
    assert version["version"] == "1.7.0", version

    work = tmp_path
    scope_key_path, jwks_path = keygen(work / "scope")
    scope_key = serialization.load_pem_private_key(scope_key_path.read_bytes(), password=None)
    scope_kid = json.loads(jwks_path.read_text())["keys"][0]["kid"]
    gateway_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (work / "gateway-key.pem").write_bytes(gateway_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    gateway_pub_pem = gateway_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    now = int(time.time())
    scope_token = jwt.encode(
        {"iss": ISS, "aud": AUD, "sub": "fixer", "iat": now, "exp": now + 900,
         "jti": uuid.uuid4().hex, "scope_id": "scope-1", "run_id": "run-1", "generation": 1,
         "actions": [REVERT_ENTRY]},
        scope_key, algorithm="ES256", headers={"kid": scope_kid},
    )

    stub = StubGitHub()
    issuer_port = spike.free_port()
    issuance = work / "var" / "issuance.jsonl"
    issuer = server.FixerIssuer(
        jwks_path, gateway_pub_pem, client_id=CLIENT_ID,
        assertion_audience=f"http://127.0.0.1:{issuer_port}/token",
        github=stub, issuance_file=issuance,
    )
    issuer_server = server.serve(issuer, "127.0.0.1", issuer_port)
    decisions: list = []
    checker = _checker(scope_key.public_key(), decisions)
    log = work / "upstream.jsonl"
    # Cache disabled: every upstream HTTP request must exchange, so the minted
    # tokens the upstream sees are exactly the issuer's mints.
    cfg = spike.gateway_config(work, issuer_port, checker.server_port, jwks_path,
                               cache={"maxEntries": 0}, actor=False)
    try:
        with spike.stack(binary, work, cfg, log) as url:
            got, data = asyncio.run(spike.call(url, scope_token))
            assert got == "ALLOWED", data
            assert stub.mints, "the gateway never exchanged at the issuer"
            minted = {m["token"] for m in stub.mints}
            bearers = {f"Bearer {t}" for t in minted}
            # The tool call carried a minted installation token.
            assert data["authorization"] in bearers
            upstream = spike.read_log(log)
            assert upstream
            # Every upstream HTTP request carried only a minted token.
            assert all(r["headers"].get("authorization") in bearers for r in upstream)
            upstream_text = "\n".join(json.dumps(r) for r in upstream)
            assert scope_token not in upstream_text
            # The mint was restricted to the scope's repository.
            assert all(m["repo"] == "demo/shop" for m in stub.mints)
            assert all(m["permissions"] == {"contents": "write", "pull_requests": "write"} for m in stub.mints)
        # The issuance ledger records fingerprints and the gateway actor, never a token.
        lines = [json.loads(line) for line in issuance.read_text().splitlines()]
        assert len(lines) == len(stub.mints)
        text = issuance.read_text()
        assert scope_token not in text
        for record, mint in zip(lines, stub.mints):
            assert record["actor"] == CLIENT_ID and record["repo"] == "demo/shop"
            assert record["fingerprint"] == hashlib.sha256(mint["token"].encode()).hexdigest()[:12]
            assert mint["token"] not in text
    finally:
        issuer_server.shutdown()
        issuer_server.server_close()
        checker.shutdown()
        checker.server_close()