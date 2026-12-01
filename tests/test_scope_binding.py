"""Certificate-bound scope tokens: binding the scope JWT to the fixing agent's mTLS identity.

Issuer side: --agent-id/--agent-cert signs the RFC 8705 §3.1 cnf.x5t#S256
thumbprint; the certificate's first SPIFFE URI SAN must equal --agent-id.
Checker side: a bound token needs the gateway-set x-agent-spiffe-id and
x-agent-client-cert headers, the forwarded certificate's SPIFFE SAN must
equal the forwarded ID, and its thumbprint must equal the signed claim.
Unbound tokens behave exactly as before. All certs are throwaway test PKI
(tests/pki_helpers.py); no SPIRE, no real identity."""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization

import pki_helpers
from karto import scope_issuer
from karto.cli import main
from karto.scope_check import (
    CLIENT_CERT_HEADER,
    SPIFFE_HEADER,
    ScopeChecker,
    load_rules,
    make_server,
)

from test_scope_issuer import ISS, AUD, pod_application_bundle, write_policy

ROOT = Path(__file__).resolve().parents[1]
RULES_FILE = ROOT / "examples" / "scoped-gateway" / "scope-rules.yaml"
AGENT_ID = "spiffe://alter.lab/ns/mcgp-demo/sa/kodbot"
OTHER_ID = "spiffe://alter.lab/ns/mcgp-demo/sa/other-agent"


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    directory = tmp_path_factory.mktemp("binding-pki")
    ca_key, ca_cert = pki_helpers.make_ca(directory)
    agent_cert, agent_key = pki_helpers.make_client_cert(directory, ca_key, ca_cert, AGENT_ID)
    other_cert, other_key = pki_helpers.make_client_cert(
        directory, ca_key, ca_cert, OTHER_ID, stem="other")
    return {"dir": directory, "agent_cert": agent_cert, "other_cert": other_cert}


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    return scope_issuer.keygen(tmp_path_factory.mktemp("binding-keys"))


@pytest.fixture
def bundle(tmp_path):
    path, _ = pod_application_bundle(tmp_path)
    return path


def _bound_token(bundle, keys, pki, tmp_path, **overrides):
    key_path, _ = keys
    token, record, claims = scope_issuer.issue(
        bundle, scope_issuer.load_policy(write_policy(tmp_path)),
        key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
        agent_id=AGENT_ID, agent_cert=pki["agent_cert"].read_bytes(), **overrides,
    )
    assert token and record["decision"] == "issued"
    return token, claims, record


def _identity_headers(pki, spiffe_id=AGENT_ID, cert="agent_cert"):
    return {
        SPIFFE_HEADER: spiffe_id,
        CLIENT_CERT_HEADER: base64.b64encode(pki[cert].read_bytes()).decode(),
    }


def _checker(keys):
    _, jwks_path = keys
    return ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE))


def _call():
    return json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "kubernetes_pods_get",
                   "arguments": {"namespace": "shop", "name": "checkout-7f9c"}},
    }).encode()


# -- issuer ------------------------------------------------------------------


def test_bound_token_signs_rfc8705_thumbprint(bundle, keys, pki, tmp_path):
    token, claims, record = _bound_token(bundle, keys, pki, tmp_path)
    expected = scope_issuer.cert_thumbprint_s256(
        scope_issuer.parse_agent_cert(pki["agent_cert"].read_bytes()))
    assert claims["cnf"] == {"x5t#S256": expected}
    # The audit record still carries no token and no certificate; the
    # binding is covered by the claims hash.
    assert token not in json.dumps(record)
    assert expected not in json.dumps(record)
    decoded = jwt.decode(token, options={"verify_signature": False})
    assert decoded["cnf"]["x5t#S256"] == expected


def test_unbound_token_has_no_cnf(bundle, keys, tmp_path):
    key_path, _ = keys
    token, _, claims = scope_issuer.issue(
        bundle, scope_issuer.load_policy(write_policy(tmp_path)),
        key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
    )
    assert token and "cnf" not in claims


@pytest.mark.parametrize("agent_id", [
    "not-a-spiffe-id", "spiffe://", "spiffe://td", "spiffe://td/",
    "https://td/agent", "spiffe://td/agent?x=1", "spiffe://td/agent#frag",
    "spiffe://user@td/agent", "spiffe://td:443/agent", "spiffe://td/a b",
    # SPIFFE-ID spec §2 regressions (PR #97 review P2)
    "spiffe://TD/agent",                    # uppercase trust domain
    "spiffe://t d/agent",                   # space in trust domain
    "spiffe://td/a//b",                     # empty path segment
    "spiffe://td/./agent",                  # dot segment
    "spiffe://td/../agent",                 # dot-dot segment
    "spiffe://td/agent/",                   # trailing slash
    "spiffe://td/agént",                    # non-ASCII
    "spiffe://td/agent%20x",                # percent-encoding is not a valid char
    "spiffe://" + "a" * 256 + "/agent",     # trust domain over 255 bytes
    "spiffe://td/" + "a" * 2048,            # total over 2048 bytes
    "spiffe://td/agent\\x",                 # backslash
])
def test_invalid_agent_id_refused(bundle, keys, pki, tmp_path, agent_id):
    key_path, _ = keys
    with pytest.raises(ValueError, match="agent-id"):
        scope_issuer.issue(
            bundle, scope_issuer.load_policy(write_policy(tmp_path)),
            key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
            agent_id=agent_id, agent_cert=pki["agent_cert"].read_bytes(),
        )


def test_agent_id_without_cert_refused(bundle, keys, tmp_path):
    key_path, _ = keys
    with pytest.raises(ValueError, match="agent-cert"):
        scope_issuer.issue(
            bundle, scope_issuer.load_policy(write_policy(tmp_path)),
            key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
            agent_id=AGENT_ID,
        )


def test_cert_spiffe_mismatch_refused(bundle, keys, pki, tmp_path):
    key_path, _ = keys
    with pytest.raises(ValueError, match="SPIFFE ID"):
        scope_issuer.issue(
            bundle, scope_issuer.load_policy(write_policy(tmp_path)),
            key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
            agent_id=OTHER_ID, agent_cert=pki["agent_cert"].read_bytes(),
        )


def test_agent_cert_without_agent_id_refused(bundle, keys, pki, tmp_path):
    """PR #97 P1: --agent-cert alone must never silently mint an unbound
    token."""
    key_path, _ = keys
    with pytest.raises(ValueError, match="--agent-cert needs --agent-id"):
        scope_issuer.issue(
            bundle, scope_issuer.load_policy(write_policy(tmp_path)),
            key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
            agent_cert=pki["agent_cert"].read_bytes(),
        )


def test_cli_agent_cert_without_agent_id_refused(tmp_path, keys, pki, bundle, capsys):
    key_path, _ = keys
    code = main([
        "issue-token", "--bundle", str(bundle), "--policy", str(write_policy(tmp_path)),
        "--key", str(key_path), "--issuer", ISS, "--audience", AUD, "--subject", "fixer",
        "--agent-cert", str(pki["agent_cert"]),
    ])
    out, err = capsys.readouterr()
    assert code == 2 and out == "" and "--agent-cert needs --agent-id" in err


def test_malformed_agent_cert_reports_the_certificate_not_none(bundle, keys, pki, tmp_path):
    """PR #97 P1: a junk --agent-cert must be reported as a certificate
    problem, never as 'SPIFFE ID None'."""
    key_path, _ = keys
    for bad in [b"not a certificate at all",
                pki["agent_cert"].read_bytes() + b"trailing junk\n",
                pki["agent_cert"].read_bytes() * 2]:
        with pytest.raises(ValueError, match="--agent-cert refused"):
            scope_issuer.issue(
                bundle, scope_issuer.load_policy(write_policy(tmp_path)),
                key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
                agent_id=AGENT_ID, agent_cert=bad,
            )


def test_der_agent_cert_refused(bundle, keys, pki, tmp_path):
    """PR #97 P1: DER input is refused; only one framed PEM block binds."""
    from cryptography import x509

    key_path, _ = keys
    der = x509.load_pem_x509_certificate(pki["agent_cert"].read_bytes()).public_bytes(
        serialization.Encoding.DER)
    with pytest.raises(ValueError, match="--agent-cert refused.*PEM"):
        scope_issuer.issue(
            bundle, scope_issuer.load_policy(write_policy(tmp_path)),
            key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
            agent_id=AGENT_ID, agent_cert=der,
        )


def test_invalid_first_spiffe_san_never_skipped(pki, tmp_path):
    """PR #97 P1: an invalid FIRST spiffe:// URI SAN is an error, never
    skipped for a later valid one — agentgateway forwards the first SAN,
    so binding a later one would attest a different identity."""
    from cryptography import x509

    bad_first = "spiffe://td/../evil"
    cert_path, _ = pki_helpers.make_client_cert(
        pki["dir"], *_ca(pki), bad_first, stem="bad-first", extra_uri_sans=[AGENT_ID])
    parsed = scope_issuer.parse_agent_cert(cert_path.read_bytes())
    with pytest.raises(ValueError, match="first SPIFFE URI SAN is malformed"):
        scope_issuer.cert_spiffe_id(parsed)
    # A valid first SAN followed by another SPIFFE SAN selects the first.
    ok_path, _ = pki_helpers.make_client_cert(
        pki["dir"], *_ca(pki), AGENT_ID, stem="two-sans", extra_uri_sans=[OTHER_ID])
    assert scope_issuer.cert_spiffe_id(
        scope_issuer.parse_agent_cert(ok_path.read_bytes())) == AGENT_ID


def _ca(pki):
    # A fresh CA for extra test certs: make_ca does not keep the key, and
    # these certs are parsed directly, never verified against a trust root.
    return pki_helpers.make_ca(pki["dir"] / "extra-ca")


def test_cli_agent_binding(tmp_path, keys, pki, bundle, capsys):
    key_path, jwks_path = keys
    code = main([
        "issue-token", "--bundle", str(bundle), "--policy", str(write_policy(tmp_path)),
        "--key", str(key_path), "--issuer", ISS, "--audience", AUD, "--subject", "fixer",
        "--agent-id", AGENT_ID, "--agent-cert", str(pki["agent_cert"]),
    ])
    out, err = capsys.readouterr()
    assert code == 0
    decoded = jwt.decode(out.strip(), options={"verify_signature": False})
    assert decoded["cnf"]["x5t#S256"] == scope_issuer.cert_thumbprint_s256(
        scope_issuer.parse_agent_cert(pki["agent_cert"].read_bytes()))
    assert "x5t#S256" in err and out.strip() not in err


def test_cli_agent_cert_mismatch_refused(tmp_path, keys, pki, bundle, capsys):
    key_path, _ = keys
    code = main([
        "issue-token", "--bundle", str(bundle), "--policy", str(write_policy(tmp_path)),
        "--key", str(key_path), "--issuer", ISS, "--audience", AUD, "--subject", "fixer",
        "--agent-id", OTHER_ID, "--agent-cert", str(pki["agent_cert"]),
    ])
    out, err = capsys.readouterr()
    assert code == 2 and out == "" and "SPIFFE ID" in err


# -- checker: direct decide --------------------------------------------------


def test_bound_token_matching_identity_allowed(bundle, keys, pki, tmp_path):
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    headers = _identity_headers(pki)
    allow, reason, _, _ = _checker(keys).decide(
        token, _call(), headers[SPIFFE_HEADER], headers[CLIENT_CERT_HEADER])
    assert allow and "in scope" in reason


def test_bound_token_missing_headers_denied(bundle, keys, pki, tmp_path):
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    checker = _checker(keys)
    headers = _identity_headers(pki)
    for spiffe, cert in [
        (None, None),
        (None, headers[CLIENT_CERT_HEADER]),
        (headers[SPIFFE_HEADER], None),
        ("", headers[CLIENT_CERT_HEADER]),
        (headers[SPIFFE_HEADER], ""),
    ]:
        allow, reason, _, _ = checker.decide(token, _call(), spiffe, cert)
        assert not allow and ("agent-bound" in reason or "binding" in reason)


def test_bound_token_wrong_certificate_denied(bundle, keys, pki, tmp_path):
    """A stolen token presented with the thief's own valid certificate:
    the SPIFFE ID differs and so does the thumbprint."""
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    headers = _identity_headers(pki, spiffe_id=OTHER_ID, cert="other_cert")
    allow, reason, _, _ = _checker(keys).decide(
        token, _call(), headers[SPIFFE_HEADER], headers[CLIENT_CERT_HEADER])
    assert not allow and "cnf thumbprint" in reason


def test_bound_token_inconsistent_headers_denied(bundle, keys, pki, tmp_path):
    """The two forwarded headers must attest the same identity: the bound
    agent's certificate with a different SPIFFE ID (or vice versa) denies."""
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    checker = _checker(keys)
    cert_b64 = base64.b64encode(pki["agent_cert"].read_bytes()).decode()
    allow, reason, _, _ = checker.decide(token, _call(), OTHER_ID, cert_b64)
    assert not allow and "does not carry the forwarded SPIFFE ID" in reason
    other_b64 = base64.b64encode(pki["other_cert"].read_bytes()).decode()
    allow, _, _, _ = checker.decide(token, _call(), AGENT_ID, other_b64)
    assert not allow


def test_bound_token_malformed_cert_header_denied(bundle, keys, pki, tmp_path):
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    checker = _checker(keys)
    from cryptography import x509

    agent_pem = pki["agent_cert"].read_bytes()
    der = x509.load_pem_x509_certificate(agent_pem).public_bytes(serialization.Encoding.DER)
    for bad in [
        "!!!not-base64!!!",
        base64.b64encode(b"not a certificate").decode(),
        base64.b64encode(der).decode(),                              # DER, not PEM
        base64.b64encode(agent_pem + b"junk\n").decode(),             # surrounding junk
        base64.b64encode(b"prefix junk\n" + agent_pem).decode(),     # leading junk
        base64.b64encode(agent_pem * 2).decode(),                    # chain of two
    ]:
        allow, reason, _, _ = checker.decide(token, _call(), AGENT_ID, bad)
        assert not allow and "binding refused" in reason


def test_forwarded_cert_with_invalid_first_san_denied(bundle, keys, pki, tmp_path):
    """PR #97 P1 (checker side): a forwarded certificate whose FIRST
    spiffe:// SAN is invalid denies even when a later SAN matches."""
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    cert_path, _ = pki_helpers.make_client_cert(
        pki["dir"], *_ca(pki), "spiffe://td/../evil", stem="chk-bad-first",
        extra_uri_sans=[AGENT_ID])
    bad_b64 = base64.b64encode(cert_path.read_bytes()).decode()
    allow, reason, _, _ = _checker(keys).decide(token, _call(), AGENT_ID, bad_b64)
    assert not allow and "no valid SPIFFE URI SAN" in reason


def test_bound_token_malformed_cnf_claim_denied(bundle, keys, pki, tmp_path):
    """A token whose cnf claim is malformed (not the RFC 8705 shape) must
    never fall back to bearer behaviour."""
    key_path, jwks_path = keys
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    kid = json.loads(jwks_path.read_text())["keys"][0]["kid"]
    now = int(time.time())
    base_claims = {
        "iss": ISS, "aud": AUD, "sub": "fixer", "iat": now, "exp": now + 600,
        "jti": "cnf-jti", "scope_id": "s", "run_id": "r", "bundle_digest": "d" * 64,
        "mode": "auto",
        "resources": [{"kind": "Pod", "api_version": "v1", "namespace": "shop",
                       "name": "checkout-7f9c"}],
        "actions": [],
    }
    headers = _identity_headers(pki)
    checker = _checker(keys)
    for cnf in [None, {"x5t#S256": ""}, {"x5t#S256": 42}, {"other": "x"}, {},
                {"x5t#S256": "a", "extra": "b"}, "string", [],
                {"x5t#S256": "a" * 42},                     # too short
                {"x5t#S256": "a" * 44},                     # too long
                {"x5t#S256": "a" * 42 + "="},               # padding char
                {"x5t#S256": "é" + "a" * 42}]:              # non-ASCII
        token = jwt.encode({**base_claims, "cnf": cnf}, key,
                           algorithm="ES256", headers={"kid": kid})
        allow, reason, _, _ = checker.decide(
            token, _call(), headers[SPIFFE_HEADER], headers[CLIENT_CERT_HEADER])
        assert not allow and "malformed cnf" in reason


def test_unbound_token_ignores_identity_headers(bundle, keys, pki, tmp_path):
    key_path, _ = keys
    token, _, _ = scope_issuer.issue(
        bundle, scope_issuer.load_policy(write_policy(tmp_path)),
        key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
    )
    checker = _checker(keys)
    # No headers, matching headers and even mismatched garbage headers: an
    # unbound token behaves exactly as before.
    for spiffe, cert in [(None, None), (AGENT_ID, "x"), ("garbage", "garbage")]:
        allow, _, _, _ = checker.decide(token, _call(), spiffe, cert)
        assert allow


def test_bound_token_protocol_verbs_need_binding(bundle, keys, pki, tmp_path):
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    checker = _checker(keys)
    headers = _identity_headers(pki)
    allow, _, _, _ = checker.decide_protocol(
        token, "GET", False, headers[SPIFFE_HEADER], headers[CLIENT_CERT_HEADER])
    assert allow
    allow, reason, _, _ = checker.decide_protocol(token, "GET", False)
    assert not allow and "agent-bound" in reason
    allow, _, _, _ = checker.decide_protocol(token, "DELETE", False)
    assert not allow


# -- checker: HTTP sidecar ---------------------------------------------------


@pytest.fixture
def server(keys):
    srv = make_server(_checker(keys), "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _post(port, body, token, extra_headers=None):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"x-scope-token": token}
    headers.update(extra_headers or {})
    try:
        conn.request("POST", "/", body=body, headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()


def test_http_bound_token_match_and_mismatch(server, keys, pki, bundle, tmp_path):
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    port = server.server_port
    assert _post(port, _call(), token, _identity_headers(pki)) == 200
    assert _post(port, _call(), token) == 403
    assert _post(port, _call(), token,
                 _identity_headers(pki, spiffe_id=OTHER_ID, cert="other_cert")) == 403


def test_http_duplicate_identity_headers_denied(server, keys, pki, bundle, tmp_path):
    """Two values for one identity header (a client copy that survived a
    misconfigured strip) must deny, not pick one."""
    import http.client

    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    headers = _identity_headers(pki)
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        conn.putrequest("POST", "/")
        conn.putheader("x-scope-token", token)
        conn.putheader(SPIFFE_HEADER, headers[SPIFFE_HEADER])
        conn.putheader(SPIFFE_HEADER, OTHER_ID)
        conn.putheader(CLIENT_CERT_HEADER, headers[CLIENT_CERT_HEADER])
        body = _call()
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        assert conn.getresponse().status == 403
    finally:
        conn.close()


# -- checker: HTTP sidecar, metadata mode (PR #97 review P2) ------------------


def _post_full(port, body, token, extra_headers=None):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"x-scope-token": token}
    headers.update(extra_headers or {})
    try:
        conn.request("POST", "/", body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _out_of_scope_call():
    return json.dumps({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "kubernetes_pods_get",
                   "arguments": {"namespace": "shop", "name": "other-pod"}},
    }).encode()


def test_http_metadata_mode_bound_token(server, keys, pki, bundle, tmp_path):
    """Metadata mode with a bound token: allow -> 200 {"allow": true};
    out-of-scope tools/call -> 200 with a JSON-RPC denyBody; a missing or
    mismatched binding is a non-tools/call-shaped refusal -> plain 403
    (the binding denies before any RPC id is validated)."""
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    port = server.server_port
    meta = {"x-scope-check-mode": "metadata"}
    identity = _identity_headers(pki)

    status, raw = _post_full(port, _call(), token, {**meta, **identity})
    assert status == 200
    assert json.loads(raw) == {"allow": True, "denyBody": ""}

    status, raw = _post_full(port, _out_of_scope_call(), token, {**meta, **identity})
    assert status == 200
    answer = json.loads(raw)
    assert answer["allow"] is False
    deny = json.loads(answer["denyBody"])
    assert deny["id"] == 7 and deny["error"]["code"] == -32001
    assert "not in scope" in deny["error"]["message"]

    # Missing binding headers: 403 even in metadata mode.
    status, _ = _post_full(port, _call(), token, meta)
    assert status == 403
    # Mismatched binding (other cert): 403.
    status, _ = _post_full(
        port, _call(), token,
        {**meta, **_identity_headers(pki, spiffe_id=OTHER_ID, cert="other_cert")})
    assert status == 403


def test_http_metadata_mode_bound_safe_methods(server, keys, pki, bundle, tmp_path):
    """POST safe methods (initialize, notifications/*) on a bound token:
    allowed with the binding, refused without it — the binding check runs
    before the safe-method pass-through."""
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    port = server.server_port
    meta = {"x-scope-check-mode": "metadata"}
    identity = _identity_headers(pki)
    for method in ("initialize", "ping", "tools/list", "notifications/initialized"):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method}).encode()
        status, raw = _post_full(port, body, token, {**meta, **identity})
        assert status == 200, method
        assert json.loads(raw) == {"allow": True, "denyBody": ""}
        status, _ = _post_full(port, body, token, meta)
        assert status == 403, method


# -- routes that require a certificate-bound token ----------------------------


def _unbound_token(bundle, keys, tmp_path):
    key_path, _ = keys
    token, _, _ = scope_issuer.issue(
        bundle, scope_issuer.load_policy(write_policy(tmp_path)),
        key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
    )
    assert token
    return token


def test_require_binding_unbound_denied_bound_allowed(bundle, keys, pki, tmp_path):
    checker = _checker(keys)
    unbound = _unbound_token(bundle, keys, tmp_path)
    headers = _identity_headers(pki)
    # Unbound token with a valid client cert still denied when required.
    allow, reason, _, _ = checker.decide(
        unbound, _call(), headers[SPIFFE_HEADER], headers[CLIENT_CERT_HEADER],
        require_binding=True)
    assert not allow and "requires a certificate-bound token" in reason
    allow, reason, _, _ = checker.decide(unbound, _call(), require_binding=True)
    assert not allow and "requires a certificate-bound token" in reason
    # Not required: bearer behaviour unchanged.
    allow, _, _, _ = checker.decide(unbound, _call())
    assert allow
    # Bound token passes when required (and the usual binding checks stay).
    bound, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    allow, reason, _, _ = checker.decide(
        bound, _call(), headers[SPIFFE_HEADER], headers[CLIENT_CERT_HEADER],
        require_binding=True)
    assert allow and "in scope" in reason
    allow, _, _, _ = checker.decide(bound, _call(), require_binding=True)
    assert not allow  # required does not waive the identity headers


def test_require_binding_malformed_cnf_denied(bundle, keys, pki, tmp_path):
    """When binding is required, a malformed cnf denies with the existing
    malformed-cnf reason — never a fallback to bearer."""
    key_path, jwks_path = keys
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    kid = json.loads(jwks_path.read_text())["keys"][0]["kid"]
    now = int(time.time())
    base_claims = {
        "iss": ISS, "aud": AUD, "sub": "fixer", "iat": now, "exp": now + 600,
        "jti": "req-cnf-jti", "scope_id": "s", "run_id": "r", "bundle_digest": "d" * 64,
        "mode": "auto",
        "resources": [{"kind": "Pod", "api_version": "v1", "namespace": "shop",
                       "name": "checkout-7f9c"}],
        "actions": [],
    }
    headers = _identity_headers(pki)
    checker = _checker(keys)
    for cnf in [None, {}, {"x5t#S256": "a" * 42}, "string"]:
        token = jwt.encode({**base_claims, "cnf": cnf}, key,
                           algorithm="ES256", headers={"kid": kid})
        allow, reason, _, _ = checker.decide(
            token, _call(), headers[SPIFFE_HEADER], headers[CLIENT_CERT_HEADER],
            require_binding=True)
        assert not allow and "malformed cnf" in reason


def test_require_binding_protocol_verbs(bundle, keys, pki, tmp_path):
    checker = _checker(keys)
    unbound = _unbound_token(bundle, keys, tmp_path)
    for method in ("GET", "DELETE"):
        allow, _, _, _ = checker.decide_protocol(unbound, method, False)
        assert allow
        allow, reason, _, _ = checker.decide_protocol(
            unbound, method, False, require_binding=True)
        assert not allow and "requires a certificate-bound token" in reason
    bound, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    headers = _identity_headers(pki)
    allow, _, _, _ = checker.decide_protocol(
        bound, "GET", False, headers[SPIFFE_HEADER], headers[CLIENT_CERT_HEADER],
        require_binding=True)
    assert allow


def test_require_binding_checker_flag(bundle, keys, pki, tmp_path):
    """--require-binding: the sidecar always requires it, no header needed."""
    _, jwks_path = keys
    checker = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE),
                           require_binding=True)
    unbound = _unbound_token(bundle, keys, tmp_path)
    headers = _identity_headers(pki)
    allow, reason, _, _ = checker.decide(
        unbound, _call(), headers[SPIFFE_HEADER], headers[CLIENT_CERT_HEADER])
    assert not allow and "requires a certificate-bound token" in reason
    bound, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    allow, _, _, _ = checker.decide(
        bound, _call(), headers[SPIFFE_HEADER], headers[CLIENT_CERT_HEADER])
    assert allow


def test_http_require_binding_header(server, keys, pki, bundle, tmp_path, caplog):
    """The route header: unbound denied, bound allowed, other values and a
    duplicated header count as absent (stricter only). Same deny path and
    INFO logging as other binding failures."""
    from karto.scope_check import REQUIRE_BINDING_HEADER

    port = server.server_port
    unbound = _unbound_token(bundle, keys, tmp_path)
    bound, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    require = {REQUIRE_BINDING_HEADER: "true"}
    with caplog.at_level(logging.INFO, logger="karto.scope-check"):
        assert _post(port, _call(), unbound, require) == 403
    assert any("deny" in r.message and "requires a certificate-bound token" in r.message
               for r in caplog.records)
    assert _post(port, _call(), bound, {**require, **_identity_headers(pki)}) == 200
    # Any other value is absent. The header can only make checks stricter;
    # through agentgateway a client copy never reaches the checker at all
    # (HTTP extAuthz forwards only Authorization + configured headers).
    for value in ("false", "True", "1", ""):
        assert _post(port, _call(), unbound, {REQUIRE_BINDING_HEADER: value}) == 200
    # Protocol verbs: GET without a body denied when required, allowed without.
    import http.client

    def _get(headers):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", "/", headers={"x-scope-token": unbound, **headers})
            return conn.getresponse().status
        finally:
            conn.close()

    assert _get(require) == 403
    assert _get({}) == 200


def test_http_require_binding_duplicate_header_absent(server, keys, bundle, tmp_path):
    import http.client
    from karto.scope_check import REQUIRE_BINDING_HEADER

    unbound = _unbound_token(bundle, keys, tmp_path)
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        conn.putrequest("POST", "/")
        conn.putheader("x-scope-token", unbound)
        conn.putheader(REQUIRE_BINDING_HEADER, "true")
        conn.putheader(REQUIRE_BINDING_HEADER, "true")
        body = _call()
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        assert conn.getresponse().status == 200
    finally:
        conn.close()


def test_http_require_binding_metadata_mode(server, keys, pki, bundle, tmp_path):
    """Metadata mode: a required-binding refusal is a non-tools/call-shaped
    refusal (no RPC id validated) -> plain 403; a bound token with the
    right cert gets the 200 allow answer."""
    from karto.scope_check import REQUIRE_BINDING_HEADER

    port = server.server_port
    meta = {"x-scope-check-mode": "metadata", REQUIRE_BINDING_HEADER: "true"}
    unbound = _unbound_token(bundle, keys, tmp_path)
    status, _ = _post_full(port, _call(), unbound, {**meta, **_identity_headers(pki)})
    assert status == 403
    bound, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    status, raw = _post_full(port, _call(), bound, {**meta, **_identity_headers(pki)})
    assert status == 200
    assert json.loads(raw) == {"allow": True, "denyBody": ""}


def test_binding_path_never_imports_fastmcp(tmp_path, keys, bundle, pki):
    """The first bound request must not cold-import fastmcp/mcp in the
    request thread (homelab 8443: ~14 s import vs the gateway's 2 s extAuthz
    timeout). Fresh interpreter: exercise the full binding path, then assert
    neither top-level package was imported."""
    import subprocess
    import sys

    _, jwks_path = keys
    token, _, _ = _bound_token(bundle, keys, pki, tmp_path)
    headers = _identity_headers(pki)
    script = tmp_path / "cold_binding.py"
    script.write_text(
        "import json, sys\n"
        "from karto.scope_check import ScopeChecker, load_rules\n"
        f"checker = ScopeChecker({str(jwks_path)!r}, {ISS!r}, {AUD!r},"
        f" load_rules({str(RULES_FILE)!r}))\n"
        f"allow, reason, _, _ = checker.decide({token!r}, {_call()!r},"
        f" {headers[SPIFFE_HEADER]!r}, {headers[CLIENT_CERT_HEADER]!r})\n"
        "assert allow, reason\n"
        "leaked = [m for m in sys.modules if m in ('fastmcp', 'mcp')]\n"
        "assert not leaked, f'binding path cold-imported: {leaked}'\n"
    )
    result = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
