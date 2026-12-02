"""The extAuthz scope checker (``karto scope-check``): fail-closed JSON-RPC
handling, token re-verification and the resource / namespace-wide rules."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from karto import scope_issuer
from karto.scope_check import ScopeChecker, load_rules, make_server

ROOT = Path(__file__).resolve().parents[1]
RULES_FILE = ROOT / "examples" / "scoped-gateway" / "scope-rules.yaml"
ISS, AUD = "karto-scope-issuer", "agentgateway"
RESOURCES = [
    {"kind": "Pod", "api_version": "v1", "namespace": "shop", "name": "checkout-7f9c"},
    {"kind": "Application", "api_version": "argoproj.io/v1alpha1", "namespace": "argocd", "name": "checkout"},
]


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    directory = tmp_path_factory.mktemp("scope-check-keys")
    return scope_issuer.keygen(directory)


@pytest.fixture(scope="module")
def checker(keys):
    _, jwks_path = keys
    return ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE))


def test_jwks_refuses_non_p256_key_labeled_es256(tmp_path):
    key = ec.generate_private_key(ec.SECP384R1()).public_key()
    entry = jwt.algorithms.ECAlgorithm.to_jwk(key, as_dict=True)
    jwks = tmp_path / "jwks.json"
    jwks.write_text(json.dumps({"keys": [{**entry, "alg": "ES256", "kid": "wrong-curve"}]}))
    with pytest.raises(ValueError, match="ES256 public keys on P-256"):
        ScopeChecker(jwks, ISS, AUD, load_rules(RULES_FILE))


def _token(keys, overrides=None, drop=(), key_pem=None):
    key_path, jwks_path = keys
    now = int(time.time())
    claims = {
        "iss": ISS, "aud": AUD, "sub": "fixer", "iat": now, "exp": now + 600,
        "jti": "test-jti", "scope_id": "scope-1", "run_id": "run-1",
        "bundle_digest": "d" * 64, "mode": "auto",
        "resources": RESOURCES, "actions": [],
    }
    claims.update(overrides or {})
    for name in drop:
        claims.pop(name, None)
    key = serialization.load_pem_private_key(key_pem or key_path.read_bytes(), password=None)
    kid = json.loads(jwks_path.read_text())["keys"][0]["kid"]
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": kid})


def _call(tool, arguments):
    return json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }).encode()


def _method(method):
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": method}).encode()


# -- resource matching -------------------------------------------------------


def test_in_scope_call_allowed(checker, keys):
    allow, reason, jti, tool = checker.decide(
        _token(keys), _call("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"})
    )
    assert allow and jti == "test-jti" and tool == "kubernetes_pods_get"
    assert "in scope" in reason


def test_out_of_scope_name_refused(checker, keys):
    allow, reason, _, _ = checker.decide(
        _token(keys), _call("kubernetes_pods_get", {"namespace": "shop", "name": "other-pod"})
    )
    assert not allow and "not in scope" in reason


def test_out_of_scope_namespace_refused(checker, keys):
    allow, _, _, _ = checker.decide(
        _token(keys), _call("kubernetes_pods_get", {"namespace": "default", "name": "checkout-7f9c"})
    )
    assert not allow


def test_kind_from_argument_matched(checker, keys):
    allow, _, _, _ = checker.decide(
        _token(keys),
        _call("kubernetes_resources_get",
              {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
               "namespace": "argocd", "name": "checkout"}),
    )
    assert allow
    # The same name under a kind the token does not carry is refused.
    allow, _, _, _ = checker.decide(
        _token(keys),
        _call("kubernetes_resources_get",
              {"apiVersion": "v1", "kind": "Secret", "namespace": "shop", "name": "checkout-7f9c"}),
    )
    assert not allow


def test_unknown_tool_refused(checker, keys):
    allow, reason, _, _ = checker.decide(
        _token(keys), _call("kubernetes_pods_exec", {"namespace": "shop", "name": "checkout-7f9c"})
    )
    assert not allow and "not in the rules" in reason


def test_missing_argument_refused(checker, keys):
    allow, _, _, _ = checker.decide(_token(keys), _call("kubernetes_pods_get", {"namespace": "shop"}))
    assert not allow
    allow, _, _, _ = checker.decide(_token(keys), _call("kubernetes_pods_get", {}))
    assert not allow


def test_namespace_wide_read_rule(checker, keys):
    # events_list names only a namespace: passes only if the token has at
    # least one resource in that namespace.
    allow, reason, _, _ = checker.decide(_token(keys), _call("kubernetes_events_list", {"namespace": "shop"}))
    assert allow and "namespace-wide" in reason
    allow, reason, _, _ = checker.decide(_token(keys), _call("kubernetes_events_list", {"namespace": "default"}))
    assert not allow and "no scoped resource" in reason
    allow, _, _, _ = checker.decide(_token(keys), _call("kubernetes_events_list", {}))
    assert not allow


# -- fail-closed request shapes ----------------------------------------------


def test_batch_refused(checker, keys):
    body = json.dumps([json.loads(_call("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"}))]).encode()
    allow, reason, _, _ = checker.decide(_token(keys), body)
    assert not allow and "one JSON-RPC object" in reason


def test_missing_body_refused(checker, keys):
    allow, reason, _, _ = checker.decide(_token(keys), None)
    assert not allow and "body" in reason
    allow, _, _, _ = checker.decide(_token(keys), b"")
    assert not allow


def test_wrong_method_refused(checker, keys):
    for method in ("resources/list", "prompts/get", "completion/complete", None, ["tools/call"]):
        allow, _, _, _ = checker.decide(_token(keys), _method(method))
        assert not allow, method


def test_safe_methods_pass_without_resource_check(checker, keys):
    for method in ("initialize", "ping", "tools/list", "server/discover", "notifications/initialized"):
        allow, reason, _, _ = checker.decide(_token(keys), _method(method))
        assert allow and reason == "not a tool call", method


def test_non_object_arguments_refused(checker, keys):
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "kubernetes_pods_get", "arguments": ["shop", "checkout-7f9c"]},
    }).encode()
    allow, _, _, _ = checker.decide(_token(keys), body)
    assert not allow


# -- token verification ------------------------------------------------------


def test_missing_header_refused(checker):
    allow, reason, _, _ = checker.decide(None, _method("initialize"))
    assert not allow and "x-scope-token" in reason


def test_expired_token_refused(checker, keys):
    now = int(time.time())
    token = _token(keys, {"iat": now - 1200, "exp": now - 600})
    allow, reason, _, _ = checker.decide(token, _method("initialize"))
    assert not allow and "ExpiredSignatureError" in reason


def test_wrong_audience_refused(checker, keys):
    allow, reason, _, _ = checker.decide(_token(keys, {"aud": "someone-else"}), _method("initialize"))
    assert not allow and "InvalidAudienceError" in reason


def test_wrong_issuer_refused(checker, keys):
    allow, reason, _, _ = checker.decide(_token(keys, {"iss": "someone-else"}), _method("initialize"))
    assert not allow and "InvalidIssuerError" in reason


def test_missing_required_claim_refused(checker, keys):
    for claim in ("jti", "scope_id", "run_id", "bundle_digest", "mode", "resources", "actions", "sub"):
        allow, reason, _, _ = checker.decide(_token(keys, drop=(claim,)), _method("initialize"))
        assert not allow and "MissingRequiredClaimError" in reason, claim


def test_foreign_signature_refused(checker, keys):
    other = ec.generate_private_key(ec.SECP256R1())
    pem = other.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    allow, reason, _, _ = checker.decide(_token(keys, key_pem=pem), _method("initialize"))
    assert not allow and "InvalidSignatureError" in reason


def test_malformed_resources_claim_refused(checker, keys):
    allow, reason, _, _ = checker.decide(_token(keys, {"resources": "shop/checkout-7f9c"}), _method("initialize"))
    assert not allow and "resources" in reason


# -- the HTTP sidecar --------------------------------------------------------


@pytest.fixture
def server(checker):
    srv = make_server(checker, "127.0.0.1", 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _request(port, method, body=None, token=None, content_length=None, extra_headers=None):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {}
    if token:
        headers["x-scope-token"] = token
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    if extra_headers:
        headers.update(extra_headers)
    try:
        conn.request(method, "/", body=body, headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()


def _request_full(port, method, body=None, token=None, extra_headers=None):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {}
    if token:
        headers["x-scope-token"] = token
    if extra_headers:
        headers.update(extra_headers)
    try:
        conn.request(method, "/", body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def _post(port, body, token=None, content_length=None):
    return _request(port, "POST", body, token, content_length)


def test_http_allow_and_deny(server, keys):
    port = server.server_port
    token = _token(keys)
    assert _post(port, _call("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"}), token) == 200
    assert _post(port, _call("kubernetes_pods_get", {"namespace": "shop", "name": "other"}), token) == 403
    assert _post(port, _method("initialize")) == 403  # no token


def test_http_truncated_body_refused(server, keys):
    # Content-Length promises more than arrives: the checker must refuse,
    # never treat the short read as "not a tool call".
    body = _call("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"})
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=10) as sock:
        request = (
            f"POST / HTTP/1.1\r\nHost: localhost\r\nx-scope-token: {_token(keys)}\r\n"
            f"Content-Length: {len(body) + 50}\r\n\r\n"
        ).encode() + body
        sock.sendall(request)
        sock.shutdown(socket.SHUT_WR)
        response = sock.recv(64)
    assert b"403" in response.split(b"\r\n")[0]


def test_http_oversized_body_refused(server, keys):
    assert _post(server.server_port, b"x" * 10, _token(keys), content_length=1 << 20) == 403


# -- the protocol verbs: GET (SSE stream), DELETE (session end) ---------------


def test_http_get_and_delete_without_body_allowed(server, keys):
    token = _token(keys)
    for method in ("GET", "DELETE"):
        assert _request(server.server_port, method, token=token) == 200, method
        assert _request(server.server_port, method, token=token, content_length=0) == 200, method
    # A POST without a body stays denied.
    assert _post(server.server_port, None, token) == 403


def test_http_get_or_delete_with_body_refused(server, keys):
    token = _token(keys)
    for method in ("GET", "DELETE"):
        assert _request(server.server_port, method, _method("initialize"), token) == 403, method
        # An oversized body is a body too: never "no body, allow".
        assert _request(server.server_port, method, b"x" * 10, token, content_length=1 << 20) == 403, method


def test_http_get_or_delete_bad_token_refused(server, keys):
    now = int(time.time())
    expired = _token(keys, {"iat": now - 1200, "exp": now - 600})
    wrong_audience = _token(keys, {"aud": "someone-else"})
    for method in ("GET", "DELETE"):
        assert _request(server.server_port, method) == 403, method  # no token
        assert _request(server.server_port, method, token=expired) == 403, method
        assert _request(server.server_port, method, token=wrong_audience) == 403, method


def test_http_get_truncated_body_refused(server, keys):
    # Content-Length promises more than arrives: a body was indicated, so
    # the GET must be refused, never treated as "no body".
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=10) as sock:
        request = (
            f"GET / HTTP/1.1\r\nHost: localhost\r\nx-scope-token: {_token(keys)}\r\n"
            f"Content-Length: 50\r\n\r\n"
        ).encode() + b"short"
        sock.sendall(request)
        sock.shutdown(socket.SHUT_WR)
        response = sock.recv(64)
    assert b"403" in response.split(b"\r\n")[0]


def test_http_chunked_get_or_delete_refused(server, keys, caplog):
    # Transfer-Encoding is a body even without a Content-Length (or with
    # Content-Length: 0): a chunked GET/DELETE must deny, never pass as
    # "no body". Even an empty chunked body counts: the header alone is
    # enough, the handler never parses chunks.
    token = _token(keys)
    variants = (
        ("", b"5\r\nhello\r\n0\r\n\r\n"),          # chunked body, no Content-Length
        ("", b"0\r\n\r\n"),                        # empty chunked body: the header alone denies
        ("Content-Length: 0\r\n", b"5\r\nhello\r\n0\r\n\r\n"),  # TE wins over a zero Content-Length
    )
    with caplog.at_level("INFO", logger="karto.scope-check"):
        for method in ("GET", "DELETE"):
            for extra_header, chunks in variants:
                with socket.create_connection(("127.0.0.1", server.server_port), timeout=10) as sock:
                    request = (
                        f"{method} / HTTP/1.1\r\nHost: localhost\r\nx-scope-token: {token}\r\n"
                        f"Transfer-Encoding: chunked\r\n{extra_header}\r\n"
                    ).encode() + chunks
                    sock.sendall(request)
                    sock.shutdown(socket.SHUT_WR)
                    response = sock.recv(64)
                assert b"403" in response.split(b"\r\n")[0], (method, extra_header, chunks)
    lines = [r.getMessage() for r in caplog.records if r.name == "karto.scope-check"]
    assert len(lines) == 6
    assert all(line.startswith(f"deny jti=test-jti tool=- reason={m} with a body")
               for line, m in zip(lines, ("GET",) * 3 + ("DELETE",) * 3))
    assert all(token not in line for line in lines)


def test_http_other_methods_refused_with_a_log_line(server, keys, caplog):
    token = _token(keys)
    with caplog.at_level("INFO", logger="karto.scope-check"):
        assert _request(server.server_port, "PUT", b"{}", token) == 403
        assert _request(server.server_port, "PATCH", token=token) == 403
        # Even a method BaseHTTPRequestHandler has never heard of: decided
        # and logged here, never the unlogged 501 default.
        assert _request(server.server_port, "FROBNICATE", token=token) == 403
    lines = [r.getMessage() for r in caplog.records if r.name == "karto.scope-check"]
    assert len(lines) == 3
    for line, method in zip(lines, ("PUT", "PATCH", "FROBNICATE")):
        assert line.startswith(f"deny jti=test-jti tool=- reason=HTTP method {method} not allowed")
        assert token not in line


def test_log_level_split_tool_calls_and_denies_info_other_allows_debug(server, keys, caplog):
    token = _token(keys)
    port = server.server_port
    with caplog.at_level("INFO", logger="karto.scope-check"):
        assert _post(port, _method("initialize"), token) == 200
        assert _post(port, _method("server/discover"), token) == 200
        assert _request(port, "GET", token=token) == 200
        assert _request(port, "DELETE", token=token) == 200
        assert _post(port, _call("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"}), token) == 200
        assert _post(port, _call("kubernetes_pods_get", {"namespace": "shop", "name": "other"}), token) == 403
        assert _request(port, "GET") == 403  # no token
    records = [r for r in caplog.records if r.name == "karto.scope-check"]
    # The four non-tool-call allows are DEBUG: invisible at INFO.
    assert len(records) == 3
    assert all(r.levelno == logging.INFO for r in records)
    messages = [r.getMessage() for r in records]
    assert messages[0].startswith("allow jti=test-jti tool=kubernetes_pods_get")
    assert messages[1].startswith("deny jti=test-jti tool=kubernetes_pods_get")
    assert messages[2].startswith("deny jti=- tool=- reason=missing x-scope-token header")

    caplog.clear()
    with caplog.at_level("DEBUG", logger="karto.scope-check"):
        _post(port, _method("initialize"), token)
        _request(port, "GET", token=token)
        _request(port, "DELETE", token=token)
    records = [r for r in caplog.records if r.name == "karto.scope-check"]
    assert len(records) == 3
    assert all(r.levelno == logging.DEBUG for r in records)
    messages = [r.getMessage() for r in records]
    assert messages[0] == "allow jti=test-jti tool=- reason=not a tool call"
    assert messages[1] == "allow jti=test-jti tool=- reason=protocol stream"
    assert messages[2] == "allow jti=test-jti tool=- reason=session end"
    assert all(token not in m for m in messages)


def test_one_log_line_per_decision_without_the_token(server, keys, caplog):
    token = _token(keys)
    with caplog.at_level("INFO", logger="karto.scope-check"):
        _post(server.server_port, _call("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"}), token)
        _post(server.server_port, _call("kubernetes_pods_get", {"namespace": "shop", "name": "other"}), token)
    lines = [r.getMessage() for r in caplog.records if r.name == "karto.scope-check"]
    assert len(lines) == 2
    assert lines[0].startswith("allow jti=test-jti tool=kubernetes_pods_get")
    assert lines[1].startswith("deny jti=test-jti tool=kubernetes_pods_get")
    assert all(token not in line for line in lines)


# -- the one write action: restart (pods_delete), single use -----------------

RESTART_ACTIONS = [{
    "kind": "Deployment", "api_version": "apps/v1", "namespace": "shop",
    "name": "checkout", "actions": ["restart"],
    "pods": ["shop/checkout-7f9c", "shop/checkout-abc12"],
}]


@pytest.fixture
def write_checker(keys):
    # Fresh per test: an allowed write consumes the token's jti.
    _, jwks_path = keys
    return ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE))


def _write_token(keys, actions=None, jti="write-jti"):
    return _token(keys, {"actions": RESTART_ACTIONS if actions is None else actions, "jti": jti})


def _delete(namespace="shop", name="checkout-7f9c"):
    return _call("kubernetes_pods_delete", {"namespace": namespace, "name": name})


def test_write_delete_of_in_scope_pod_allowed(write_checker, keys):
    allow, reason, jti, tool = write_checker.decide(_write_token(keys), _delete())
    assert allow and jti == "write-jti" and tool == "kubernetes_pods_delete"
    assert "shop/checkout-7f9c" in reason and "restart" in reason


def test_write_pod_not_in_pods_refused_and_does_not_consume(write_checker, keys):
    token = _write_token(keys)
    allow, reason, _, _ = write_checker.decide(token, _delete(name="other-pod"))
    assert not allow and "shop/other-pod" in reason
    # The refused write consumed nothing: the approved delete still passes.
    allow, _, _, _ = write_checker.decide(token, _delete())
    assert allow


def test_write_other_namespace_refused(write_checker, keys):
    allow, reason, _, _ = write_checker.decide(_write_token(keys), _delete(namespace="default"))
    assert not allow and "default/checkout-7f9c" in reason


def test_write_without_restart_grant_refused(write_checker, keys):
    # The Deployment entry exists but restart is not approved.
    scale_only = [{**RESTART_ACTIONS[0], "actions": ["scale"]}]
    allow, reason, _, _ = write_checker.decide(_write_token(keys, scale_only), _delete())
    assert not allow and "restart" in reason
    # restart approved but no pods claim: nothing may be deleted.
    no_pods = [{k: v for k, v in RESTART_ACTIONS[0].items() if k != "pods"}]
    allow, _, _, _ = write_checker.decide(_write_token(keys, no_pods), _delete())
    assert not allow
    # A malformed actions entry is a refusal, never a crash.
    allow, _, _, _ = write_checker.decide(_write_token(keys, ["not-an-entry"]), _delete())
    assert not allow


def test_reads_only_token_write_refused(write_checker, keys):
    allow, reason, _, _ = write_checker.decide(_token(keys), _delete())  # actions: []
    assert not allow and "restart" in reason


def test_second_write_with_same_jti_refused_reads_still_allowed(write_checker, keys):
    token = _write_token(keys)
    allow, _, _, _ = write_checker.decide(token, _delete())
    assert allow
    # Even another in-scope pod: one write per token.
    allow, reason, _, _ = write_checker.decide(token, _delete(name="checkout-abc12"))
    assert not allow and "already used" in reason
    allow, _, _, _ = write_checker.decide(token, _delete())
    assert not allow
    # Reads stay allowed until exp.
    allow, _, _, _ = write_checker.decide(
        token, _call("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"})
    )
    assert allow


def test_no_state_file_warns_that_single_use_ends_at_restart(keys, tmp_path, caplog):
    _, jwks_path = keys
    with caplog.at_level("WARNING", logger="karto.scope-check"):
        ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE),
                     state_file=tmp_path / "used-jtis")
        assert "--state-file" not in caplog.text
        ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE))
    assert "--state-file" in caplog.text


def test_state_file_survives_a_sidecar_restart(keys, tmp_path):
    import stat

    _, jwks_path = keys
    state = tmp_path / "used-jtis"
    first = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE), state_file=state)
    allow, _, _, _ = first.decide(_write_token(keys), _delete())
    assert allow
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    assert state.read_text().splitlines() == ["write-jti"]
    # A restarted sidecar loads the file: the same jti cannot write again.
    second = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE), state_file=state)
    allow, reason, _, _ = second.decide(_write_token(keys), _delete())
    assert not allow and "already used" in reason
    # A different token still writes; the file is append-only.
    allow, _, _, _ = second.decide(_write_token(keys, jti="another-jti"), _delete())
    assert allow
    assert state.read_text().splitlines() == ["write-jti", "another-jti"]


def test_two_sidecars_sharing_a_state_file_admit_a_token_once(keys, tmp_path):
    """Two checkers started on one --state-file before either writes (two
    sidecars) must still accept a write token only once, also when both
    race on it."""
    import threading

    _, jwks_path = keys
    state = tmp_path / "used-jtis"
    first, second = (
        ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE), state_file=state)
        for _ in range(2)
    )
    assert first.decide(_write_token(keys), _delete())[0]
    allow, reason, _, _ = second.decide(_write_token(keys), _delete())
    assert not allow and "already used" in reason

    results = []
    def race(checker):
        results.append(checker.decide(_write_token(keys, jti="raced-jti"), _delete())[0])
    threads = [threading.Thread(target=race, args=(c,)) for c in (first, second) * 4]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False] * 7 + [True]
    assert state.read_text().splitlines() == ["write-jti", "raced-jti"]


def test_preexisting_permissive_state_file_refused(keys, tmp_path):
    _, jwks_path = keys
    state = tmp_path / "used-jtis"
    state.write_text("write-jti\n")
    state.chmod(0o666)
    # A writable history could have had a used jti removed: never trust it.
    with pytest.raises(ValueError, match="0600"):
        ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE), state_file=state)


def test_state_file_chmod_permissive_at_runtime_denies(keys, tmp_path):
    _, jwks_path = keys
    state = tmp_path / "used-jtis"
    checker = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE), state_file=state)
    allow, _, _, _ = checker.decide(_write_token(keys, jti="first-jti"), _delete())
    assert allow
    state.chmod(0o666)
    allow, reason, _, _ = checker.decide(_write_token(keys, jti="second-jti"), _delete())
    assert not allow and "shop/checkout-7f9c" in reason
    # Nothing was consumed by the failed record: with 0600 restored it passes.
    state.chmod(0o600)
    allow, _, _, _ = checker.decide(_write_token(keys, jti="second-jti"), _delete())
    assert allow


def test_write_persistence_failure_denies_with_one_audit_line(keys, tmp_path, caplog):
    _, jwks_path = keys
    state = tmp_path / "missing-dir" / "used-jtis"  # parent does not exist
    checker = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE), state_file=state)
    srv = make_server(checker, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        token = _write_token(keys)
        with caplog.at_level("INFO", logger="karto.scope-check"):
            assert _post(srv.server_port, _delete(), token) == 403
            lines = [r.getMessage() for r in caplog.records if r.name == "karto.scope-check"]
        assert len(lines) == 1
        assert lines[0].startswith("deny jti=write-jti tool=kubernetes_pods_delete")
        assert "shop/checkout-7f9c" in lines[0]
        assert token not in lines[0]
        # The failed record consumed nothing: once the parent exists, the
        # same token's write is allowed and recorded.
        state.parent.mkdir()
        assert _post(srv.server_port, _delete(), token) == 200
        assert state.read_text().splitlines() == ["write-jti"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_write_batch_refused(write_checker, keys):
    body = json.dumps([json.loads(_delete())]).encode()
    allow, reason, _, _ = write_checker.decide(_write_token(keys), body)
    assert not allow and "one JSON-RPC object" in reason
    # The batch consumed nothing.
    allow, _, _, _ = write_checker.decide(_write_token(keys), _delete())
    assert allow


def test_write_missing_arguments_refused(write_checker, keys):
    allow, _, _, _ = write_checker.decide(
        _write_token(keys), _call("kubernetes_pods_delete", {"namespace": "shop"})
    )
    assert not allow
    allow, _, _, _ = write_checker.decide(_write_token(keys), _call("kubernetes_pods_delete", {}))
    assert not allow


def test_write_decision_lines_carry_namespace_and_name(write_checker, keys, caplog):
    srv = make_server(write_checker, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        token = _write_token(keys)
        with caplog.at_level("INFO", logger="karto.scope-check"):
            assert _post(srv.server_port, _delete(), token) == 200
            assert _post(srv.server_port, _delete(), token) == 403
        lines = [r.getMessage() for r in caplog.records if r.name == "karto.scope-check"]
        assert len(lines) == 2
        assert lines[0].startswith("allow jti=write-jti tool=kubernetes_pods_delete")
        assert lines[1].startswith("deny jti=write-jti tool=kubernetes_pods_delete")
        assert all("shop/checkout-7f9c" in line for line in lines)
        assert all(token not in line for line in lines)
    finally:
        srv.shutdown()
        srv.server_close()


def test_malformed_write_rules_refuse(tmp_path):
    path = tmp_path / "rules.yaml"
    for rule in (
        "action: restart\n    namespace_arg: namespace\n    name_arg: name\n",  # no target_kind
        "action: restart\n    target_kind: Deployment\n    namespace_arg: namespace\n",  # no name_arg
        "action: restart\n    target_kind: Deployment\n    kind: Pod\n"
        "    namespace_arg: namespace\n    name_arg: name\n",  # kind on a write rule
        "target_kind: Deployment\n    namespace_arg: namespace\n    name_arg: name\n",  # no action
    ):
        path.write_text(f"tools:\n  kubernetes_pods_delete:\n    {rule}")
        with pytest.raises(ValueError):
            load_rules(path)


# -- the shipped rules file --------------------------------------------------


def test_shipped_rules_read_unchanged_plus_one_write_rule():
    rules = load_rules(RULES_FILE)
    assert set(rules) == {
        "kubernetes_pods_get", "kubernetes_resources_get",
        "kubernetes_events_list", "kubernetes_pods_delete",
    }
    assert "name_arg" not in rules["kubernetes_events_list"]  # namespace-wide read
    assert rules["kubernetes_resources_get"]["kind_arg"] == "kind"
    assert rules["kubernetes_pods_delete"] == {
        "action": "restart", "target_kind": "Deployment", "api_version": "v1",
        "namespace_arg": "namespace", "name_arg": "name",
    }


def test_malformed_rules_refuse(tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_text("tools: {}\n")
    with pytest.raises(ValueError):
        load_rules(path)
    path.write_text("tools:\n  t:\n    kind: Pod\n    kind_arg: kind\n    namespace_arg: namespace\n")
    with pytest.raises(ValueError):
        load_rules(path)
    path.write_text("tools:\n  t:\n    kind: Pod\n")
    with pytest.raises(ValueError):
        load_rules(path)


# -- metadata mode (opt-in JSON-RPC refusal body for tools/call) -------------


def test_metadata_mode_allow_and_tools_call_deny(write_checker, keys):
    srv = make_server(write_checker, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    meta = {"x-scope-check-mode": "metadata"}
    try:
        port = srv.server_port
        token = _write_token(keys)

        # Allowed protocol + read + write return HTTP 200 with allow=true, denyBody=""
        for method, body in (
            ("GET", None),
            ("DELETE", None),
            ("POST", _method("initialize")),
            ("POST", _call("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"})),
            ("POST", _delete()),
        ):
            status, headers, raw = _request_full(port, method, body, token, extra_headers=meta)
            assert status == 200, (method, body)
            assert headers.get("Content-Type") == "application/json"
            assert json.loads(raw) == {"allow": True, "denyBody": ""}

        # Denied tools/call (out-of-scope pod and single-use replay) return HTTP 200
        # with allow=false and a JSON-RPC error denyBody carrying the request id and reason.
        for req_id, req_body, expected_snippet in (
            (0, json.dumps({
                "jsonrpc": "2.0", "id": 0, "method": "tools/call",
                "params": {"name": "kubernetes_pods_delete", "arguments": {"namespace": "shop", "name": "other-pod"}, "extra": "DO-NOT-ECHO"},
            }).encode(), "not in the approved pods"),
            ("req-replay", json.dumps({
                "jsonrpc": "2.0", "id": "req-replay", "method": "tools/call",
                "params": {"name": "kubernetes_pods_delete", "arguments": {"namespace": "shop", "name": "checkout-abc12"}},
            }).encode(), "already used"),
            (42, json.dumps({
                "jsonrpc": "2.0", "id": 42, "method": "tools/call",
                "params": {"name": "kubernetes_pods_exec", "arguments": {"namespace": "shop", "name": "checkout-7f9c"}},
            }).encode(), "not in the rules"),
        ):
            status, headers, raw = _request_full(port, "POST", req_body, token, extra_headers=meta)
            assert status == 200
            assert headers.get("Content-Type") == "application/json"
            envelope = json.loads(raw)
            assert envelope["allow"] is False
            deny_body = envelope["denyBody"]
            assert isinstance(deny_body, str) and deny_body
            assert len(deny_body.encode("utf-8")) <= 1024
            assert "DO-NOT-ECHO" not in deny_body
            assert token not in deny_body
            rpc_resp = json.loads(deny_body)
            assert rpc_resp["jsonrpc"] == "2.0"
            assert rpc_resp["id"] == req_id
            assert rpc_resp["error"]["code"] == -32001
            assert expected_snippet in rpc_resp["error"]["message"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_metadata_mode_non_tool_call_denies_stay_403(server, keys):
    port = server.server_port
    token = _token(keys)
    meta = {"x-scope-check-mode": "metadata"}
    now = int(time.time())
    expired = _token(keys, {"iat": now - 1200, "exp": now - 600})
    bad_resources = _token(keys, {"resources": "not-a-list"})
    batch = json.dumps([json.loads(_call("kubernetes_pods_get", {"namespace": "shop", "name": "other"}))]).encode()
    no_id_call = json.dumps({
        "jsonrpc": "2.0", "method": "tools/call",
        "params": {"name": "kubernetes_pods_get", "arguments": {"namespace": "shop", "name": "other"}},
    }).encode()
    bool_id_call = json.dumps({
        "jsonrpc": "2.0", "id": True, "method": "tools/call",
        "params": {"name": "kubernetes_pods_get", "arguments": {"namespace": "shop", "name": "other"}},
    }).encode()
    huge_id_call = json.dumps({
        "jsonrpc": "2.0", "id": "x" * 200, "method": "tools/call",
        "params": {"name": "kubernetes_pods_get", "arguments": {"namespace": "shop", "name": "other"}},
    }).encode()

    for method, body, tok in (
        ("POST", _call("kubernetes_pods_get", {"namespace": "shop", "name": "other"}), None),
        ("POST", _call("kubernetes_pods_get", {"namespace": "shop", "name": "other"}), expired),
        ("POST", _call("kubernetes_pods_get", {"namespace": "shop", "name": "other"}), bad_resources),
        ("POST", None, token),
        ("POST", b"{not-json", token),
        ("POST", batch, token),
        ("POST", _method("resources/list"), token),
        ("POST", no_id_call, token),
        ("POST", bool_id_call, token),
        ("POST", huge_id_call, token),
        ("GET", _method("initialize"), token),
        ("PUT", b"{}", token),
    ):
        status, _, raw = _request_full(port, method, body, tok, extra_headers=meta)
        assert status == 403, (method, body)
        assert raw == b""


def test_metadata_mode_deny_body_size_capped(server, keys):
    port = server.server_port
    token = _token(keys)
    huge_name = "a" * 4000
    req_body = json.dumps({
        "jsonrpc": "2.0", "id": "id-cap", "method": "tools/call",
        "params": {"name": "kubernetes_pods_get", "arguments": {"namespace": "shop", "name": huge_name}},
    }).encode()
    status, _, raw = _request_full(port, "POST", req_body, token, extra_headers={"x-scope-check-mode": "metadata"})
    assert status == 200
    envelope = json.loads(raw)
    assert envelope["allow"] is False
    deny_body = envelope["denyBody"]
    assert len(deny_body.encode("utf-8")) <= 1024
    rpc_resp = json.loads(deny_body)
    assert rpc_resp["id"] == "id-cap"
    assert rpc_resp["error"]["code"] == -32001
    assert rpc_resp["error"]["message"].startswith("scope-check denied: Pod shop/")


def test_metadata_mode_deny_body_unicode_size_capped_preserves_reason(server, keys):
    port = server.server_port
    token = _token(keys)
    unicode_name = "界" * 400
    req_body = json.dumps({
        "jsonrpc": "2.0", "id": "id-unicode", "method": "tools/call",
        "params": {"name": "kubernetes_pods_get", "arguments": {"namespace": "shop", "name": unicode_name}},
    }).encode()
    status, _, raw = _request_full(port, "POST", req_body, token, extra_headers={"x-scope-check-mode": "metadata"})
    assert status == 200
    envelope = json.loads(raw)
    assert envelope["allow"] is False
    deny_body = envelope["denyBody"]
    assert len(deny_body.encode("utf-8")) <= 1024
    rpc_resp = json.loads(deny_body)
    assert rpc_resp["id"] == "id-unicode"
    assert rpc_resp["error"]["code"] == -32001
    msg = rpc_resp["error"]["message"]
    assert msg.startswith("scope-check denied: Pod shop/"), repr(msg)
    assert "界" in msg


def test_metadata_mode_requires_exact_single_header(server, keys):
    port = server.server_port
    token = _token(keys)
    denied = _call("kubernetes_pods_get", {"namespace": "shop", "name": "other"})
    # Wrong header value stays 403
    assert _request(port, "POST", denied, token, extra_headers={"x-scope-check-mode": "other"}) == 403
    # Duplicate header stays 403
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        req = (
            f"POST / HTTP/1.1\r\nHost: localhost\r\nx-scope-token: {token}\r\n"
            f"x-scope-check-mode: metadata\r\nx-scope-check-mode: metadata\r\n"
            f"Content-Length: {len(denied)}\r\n\r\n"
        ).encode() + denied
        sock.sendall(req)
        sock.shutdown(socket.SHUT_WR)
        response = sock.recv(128)
    assert b"403" in response.split(b"\r\n")[0]