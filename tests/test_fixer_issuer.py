"""The fixer issuer RFC 8693 /token exchange, driven directly with a
stub GitHub client (no real GitHub calls). Covers the scoped mint and its
fingerprint-only issuance ledger, revocation at expiry, and refusal on bad
audience, expired token, wrong client assertion and a repository outside the
signed scope. The pinned-gateway end-to-end proof lives in
test_fixer_issuer_e2e.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import secrets
import stat
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from karto import scope_issuer

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("fixer_issuer_server", ROOT / "contrib" / "fixer-issuer" / "server.py")
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)

ISS, AUD = "karto-scope-issuer", "agentgateway"
CLIENT_ID = "agentgateway-fixer"
ASSERTION_AUD = "https://fixer-issuer.test/token"
REVERT_ENTRY = {
    "kind": "PullRequest", "api_version": None, "namespace": None,
    "name": "42", "actions": ["revert_pr"], "repo": "demo/shop",
}
PERMISSIONS = {"contents": "write", "pull_requests": "write"}


class StubGitHub:
    """The injectable GitHub boundary: records every mint and revocation."""

    def __init__(self, ttl=3600):
        self.ttl = ttl
        self.mints: list[dict] = []
        self.revoked: list[str] = []
        self.fail = False
        # Number of upcoming revoke calls to fail (transient GitHub errors).
        self.fail_revokes = 0
        self.attempted_event = threading.Event()
        self.revoked_event = threading.Event()

    def create_installation_token(self, repo, permissions):
        if self.fail:
            raise RuntimeError("github unavailable")
        token = f"ghs_stub_{len(self.mints) + 1}_{secrets.token_hex(4)}"
        exp = int(time.time()) + self.ttl
        self.mints.append({"repo": repo, "permissions": permissions, "token": token, "exp": exp})
        return token, exp

    def revoke_installation_token(self, token):
        self.attempted_event.set()
        if self.fail_revokes > 0:
            self.fail_revokes -= 1
            raise RuntimeError("github revoke unavailable")
        self.revoked.append(token)
        self.revoked_event.set()


def _gateway_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _public_pem(key):
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


@pytest.fixture
def rig(tmp_path):
    """A FixerIssuer with a stub GitHub client, fresh scope keys and a gateway key."""
    key_path, jwks_path = scope_issuer.keygen(tmp_path / "keys")
    gateway_key = _gateway_key()
    stub = StubGitHub()
    issuance = tmp_path / "var" / "issuance.jsonl"
    issuer = server.FixerIssuer(
        jwks_path, _public_pem(gateway_key),
        client_id=CLIENT_ID, assertion_audience=ASSERTION_AUD,
        github=stub, issuance_file=issuance,
    )
    return {"issuer": issuer, "stub": stub, "key_path": key_path, "jwks_path": jwks_path,
            "gateway_key": gateway_key, "issuance": issuance}


def _scope_token(rig, *, actions=None, exp=None, aud=AUD, iss=ISS, **extra):
    key = serialization.load_pem_private_key(rig["key_path"].read_bytes(), password=None)
    kid = scope_issuer.public_jwk(key.public_key())["kid"]
    now = int(time.time())
    claims = {
        "iss": iss, "aud": aud, "sub": "fixer", "iat": now, "exp": now + 900 if exp is None else exp,
        "jti": uuid.uuid4().hex, "scope_id": "scope-1", "run_id": "run-1", "generation": 1,
        "actions": [REVERT_ENTRY] if actions is None else actions, **extra,
    }
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": kid})


def _assertion(rig, *, key=None, aud=ASSERTION_AUD, client_id=CLIENT_ID, **overrides):
    now = int(time.time())
    claims = {
        "iss": client_id, "sub": client_id, "aud": aud,
        "iat": now - 10, "nbf": now - 10, "exp": now + 300, "jti": uuid.uuid4().hex, **overrides,
    }
    return jwt.encode(claims, key or rig["gateway_key"], algorithm="RS256", headers={"kid": "gw-1"})


def _form(subject, assertion, **extra):
    return {
        "grant_type": server.GRANT, "client_assertion_type": server.ASSERTION_TYPE,
        "client_id": CLIENT_ID, "client_assertion": assertion,
        "subject_token_type": server.JWT_TYPE, "subject_token": subject, **extra,
    }


def _ledger(rig):
    return [json.loads(line) for line in rig["issuance"].read_text().splitlines()]


# -- the happy path ----------------------------------------------------------


def test_exchange_mints_scoped_token_and_logs_fingerprint(rig):
    subject = _scope_token(rig)
    status, body = rig["issuer"].exchange(_form(subject, _assertion(rig)))
    assert status == 200
    assert body["issued_token_type"] == server.ACCESS_TYPE and body["token_type"] == "Bearer"
    mint = rig["stub"].mints[0]
    assert body["access_token"] == mint["token"]
    assert mint["repo"] == "demo/shop" and mint["permissions"] == PERMISSIONS
    # GitHub's hour is longer than the scope: expires_in is capped by the scope.
    assert 0 < body["expires_in"] <= 900
    lines = _ledger(rig)
    assert len(lines) == 1
    record = lines[0]
    assert record["scope_id"] == "scope-1" and record["sub"] == "fixer"
    assert record["actor"] == CLIENT_ID and record["repo"] == "demo/shop"
    assert record["permissions"] == PERMISSIONS
    assert record["fingerprint"] == hashlib.sha256(mint["token"].encode()).hexdigest()[:12]
    # The ledger expiry is capped by the scope token, never GitHub's full hour.
    assert record["exp"] <= mint["exp"] and record["iat"] <= record["exp"]
    assert record["exp"] - record["iat"] <= 900
    text = rig["issuance"].read_text()
    assert mint["token"] not in text and "access_token" not in text
    assert stat.S_IMODE(rig["issuance"].stat().st_mode) == 0o600
    assert stat.S_IMODE(rig["issuance"].parent.stat().st_mode) == 0o700


def test_expires_in_capped_by_scope_exp(rig):
    now = int(time.time())
    subject = _scope_token(rig, exp=now + 120)
    status, body = rig["issuer"].exchange(_form(subject, _assertion(rig)))
    assert status == 200 and body["expires_in"] <= 120
    assert _ledger(rig)[0]["exp"] == now + 120  # min(github hour, scope exp)


def test_resource_parameter_never_sets_repo(rig):
    subject = _scope_token(rig)
    status, _ = rig["issuer"].exchange(
        _form(subject, _assertion(rig), resource="https://github.com/evil/repo", repository="evil/repo")
    )
    assert status == 200
    assert rig["stub"].mints[0]["repo"] == "demo/shop"  # only the signed scope's repo


def test_real_issued_scope_token_exchanges(rig, tmp_path):
    """A token signed by karto issue-token from a verified bundle (approved
    revert_pr) exchanges here: the schema extension and the issuer agree."""
    from test_scope_issuer import pod_application_bundle, write_policy

    bundle, result = pod_application_bundle(tmp_path)
    key_path, jwks_path = rig["key_path"], rig["jwks_path"]
    # Re-issue with the rig's keys so the issuer's JWKS verifies the token.
    token, record, _ = scope_issuer.issue(
        bundle, scope_issuer.load_policy(write_policy(tmp_path, mode="manual")),
        key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD, subject="fixer",
        approve=result["scope_id"], approve_actions=["PullRequest:42:revert_pr"],
    )
    assert token and record["decision"] == "issued"
    status, body = rig["issuer"].exchange(_form(token, _assertion(rig)))
    assert status == 200, body
    assert rig["stub"].mints[0]["repo"] == "demo/shop"
    assert _ledger(rig)[0]["generation"] == result["generation"]


# -- revocation --------------------------------------------------------------


def test_revocation_at_expiry(rig):
    status, body = rig["issuer"].exchange(_form(_scope_token(rig), _assertion(rig)))
    assert status == 200
    token = body["access_token"]
    exp = _ledger(rig)[0]["exp"]
    assert rig["issuer"].revoke_due(now=exp - 1) == 0
    assert rig["stub"].revoked == []
    assert rig["issuer"].revoke_due(now=exp) == 1
    assert rig["stub"].revoked == [token] and rig["issuer"].revocations == [token]
    assert rig["issuer"].revoke_due(now=exp + 10) == 0  # already revoked


def test_background_revoker_revokes_at_expiry(rig, tmp_path):
    # A safely live subject (signed against real time, exp = now + 900) and the
    # issuer's injectable clock: advance the clock past expiry and wake the
    # revoker, then wait on a bounded completion event. No wall-clock race.
    holder = {"now": int(time.time())}
    issuer = server.FixerIssuer(
        rig["jwks_path"], _public_pem(rig["gateway_key"]),
        client_id=CLIENT_ID, assertion_audience=ASSERTION_AUD,
        github=rig["stub"], issuance_file=tmp_path / "bg" / "issuance.jsonl",
        clock=lambda: holder["now"],
    )
    status, body = issuer.exchange(_form(_scope_token(rig), _assertion(rig)))
    assert status == 200
    token = body["access_token"]
    issuer.start_revoker()
    try:
        holder["now"] += 100000  # well past the job's expiry
        issuer.wake_revoker()
        assert rig["stub"].revoked_event.wait(timeout=10)
    finally:
        issuer.stop_revoker()
    assert rig["stub"].revoked == [token]


# -- refusals ----------------------------------------------------------------


def test_bad_audience_refused(rig):
    subject = _scope_token(rig, aud="vault")
    status, body = rig["issuer"].exchange(_form(subject, _assertion(rig)))
    assert status == 400 and body["error"] == "invalid_request"
    assert rig["stub"].mints == [] and not rig["issuance"].exists()


def test_expired_subject_refused(rig):
    subject = _scope_token(rig, exp=int(time.time()) - 60)
    status, body = rig["issuer"].exchange(_form(subject, _assertion(rig)))
    assert status == 400 and body["error"] == "invalid_request"
    assert rig["stub"].mints == [] and not rig["issuance"].exists()


def test_wrong_client_assertion_refused(rig):
    subject = _scope_token(rig)
    # Signed by a key the issuer does not trust.
    status, body = rig["issuer"].exchange(_form(subject, _assertion(rig, key=_gateway_key())))
    assert status == 401 and body["error"] == "invalid_client"
    # Right key, wrong assertion audience.
    status, body = rig["issuer"].exchange(_form(subject, _assertion(rig, aud="https://elsewhere/token")))
    assert status == 401 and body["error"] == "invalid_client"
    # Unknown client id.
    form = _form(subject, _assertion(rig))
    form["client_id"] = "someone-else"
    status, body = rig["issuer"].exchange(form)
    assert status == 401 and body["error"] == "invalid_client"
    assert rig["stub"].mints == [] and not rig["issuance"].exists()


def test_repo_outside_scope_refused(rig):
    # Reads only: no approved revert_pr, so no repository is grantable.
    status, body = rig["issuer"].exchange(_form(_scope_token(rig, actions=[]), _assertion(rig)))
    assert status == 400 and body["error"] == "invalid_request"
    # An approved revert_pr without a nonempty repo is not grantable.
    no_repo = {**REVERT_ENTRY, "repo": None}
    status, body = rig["issuer"].exchange(_form(_scope_token(rig, actions=[no_repo]), _assertion(rig)))
    assert status == 400 and body["error"] == "invalid_request"
    # A non-GitHub action alone grants nothing.
    deploy = {"kind": "Deployment", "api_version": "apps/v1", "namespace": "shop",
              "name": "checkout", "actions": ["restart"]}
    status, body = rig["issuer"].exchange(_form(_scope_token(rig, actions=[deploy]), _assertion(rig)))
    assert status == 400 and body["error"] == "invalid_request"
    assert rig["stub"].mints == [] and not rig["issuance"].exists()


def test_ambiguous_repos_refused(rig):
    other = {**REVERT_ENTRY, "name": "43", "repo": "other/repo"}
    status, body = rig["issuer"].exchange(_form(_scope_token(rig, actions=[REVERT_ENTRY, other]), _assertion(rig)))
    assert status == 400 and body["error"] == "invalid_request"
    assert rig["stub"].mints == []


def test_github_failure_fails_closed(rig):
    rig["stub"].fail = True
    status, body = rig["issuer"].exchange(_form(_scope_token(rig), _assertion(rig)))
    assert status == 502 and body["error"] == "server_error"
    assert not rig["issuance"].exists()


def test_missing_grant_or_assertion_refused(rig):
    subject = _scope_token(rig)
    form = _form(subject, _assertion(rig))
    form["grant_type"] = "client_credentials"
    status, body = rig["issuer"].exchange(form)
    assert status == 400 and body["error"] == "invalid_request"
    form = _form(subject, _assertion(rig))
    del form["client_assertion"]
    status, body = rig["issuer"].exchange(form)
    assert status == 401 and body["error"] == "invalid_client"
    assert rig["stub"].mints == []


# -- P1: durable, fault-tolerant revocation ----------------------------------


def test_revoke_due_keeps_failed_jobs_and_retries(rig):
    issuer = rig["issuer"]
    s1, b1 = issuer.exchange(_form(_scope_token(rig), _assertion(rig)))
    s2, b2 = issuer.exchange(_form(_scope_token(rig), _assertion(rig)))
    assert s1 == 200 and s2 == 200
    t1, t2 = b1["access_token"], b2["access_token"]
    exp = max(r["exp"] for r in _ledger(rig))
    rig["stub"].fail_revokes = 1  # the first revoke call fails transiently
    # At expiry one revocation succeeds, the failed one is kept (not dropped).
    assert issuer.revoke_due(now=exp) == 1
    assert rig["stub"].revoked == [t2]
    assert len(issuer._pending) == 1
    failed = issuer._pending[0]
    assert failed["token"] == t1 and failed["attempts"] == 1
    assert failed["next_retry"] > exp  # bounded backoff
    # Before the backoff elapses the failed job is not retried.
    assert issuer.revoke_due(now=exp) == 0
    # After the backoff it retries and succeeds; nothing is left pending.
    assert issuer.revoke_due(now=failed["next_retry"]) == 1
    assert set(rig["stub"].revoked) == {t1, t2}
    assert issuer._pending == []


def test_background_revoker_survives_failure_and_later_issuance(rig, tmp_path):
    holder = {"now": int(time.time())}
    stub = rig["stub"]
    issuer = server.FixerIssuer(
        rig["jwks_path"], _public_pem(rig["gateway_key"]),
        client_id=CLIENT_ID, assertion_audience=ASSERTION_AUD,
        github=stub, issuance_file=tmp_path / "survive" / "issuance.jsonl",
        clock=lambda: holder["now"],
    )
    status, body = issuer.exchange(_form(_scope_token(rig), _assertion(rig)))
    assert status == 200
    t1 = body["access_token"]
    stub.fail_revokes = 1
    issuer.start_revoker()
    try:
        holder["now"] += 100000
        issuer.wake_revoker()
        assert stub.attempted_event.wait(timeout=10)  # the failing attempt happened
        assert issuer._thread.is_alive()  # the RuntimeError did not kill the worker
        stub.attempted_event.clear()
        stub.revoked_event.clear()
        holder["now"] += 100000  # past the backoff
        issuer.wake_revoker()
        assert stub.revoked_event.wait(timeout=10)
        assert t1 in stub.revoked
        # A later issuance is still revoked by the same surviving worker.
        stub.revoked_event.clear()
        status, body = issuer.exchange(_form(_scope_token(rig), _assertion(rig)))
        assert status == 200
        t2 = body["access_token"]
        assert stub.revoked_event.wait(timeout=10)
        assert t2 in stub.revoked
        assert issuer._thread.is_alive()
    finally:
        issuer.stop_revoker()


def test_revocation_state_survives_restart(rig):
    issuer = rig["issuer"]
    status, body = issuer.exchange(_form(_scope_token(rig), _assertion(rig)))
    assert status == 200
    token = body["access_token"]
    exp = _ledger(rig)[0]["exp"]
    state = issuer.state_file
    assert state.exists()
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    assert stat.S_IMODE(state.parent.stat().st_mode) == 0o700
    # The raw token lives only in the state file, never in the audit ledger.
    assert token in state.read_text()
    assert token not in rig["issuance"].read_text()
    # A fresh issuer over the same paths (a restart) reloads the pending job.
    revived = server.FixerIssuer(
        rig["jwks_path"], _public_pem(rig["gateway_key"]),
        client_id=CLIENT_ID, assertion_audience=ASSERTION_AUD,
        github=rig["stub"], issuance_file=rig["issuance"],
    )
    assert len(revived._pending) == 1
    assert revived.revoke_due(now=exp) == 1
    assert rig["stub"].revoked == [token]
    assert json.loads(state.read_text()) == []  # revoked job removed


# -- P2: replay, audit failure, headers, modes -------------------------------


def test_client_assertion_replay_refused(rig):
    issuer = rig["issuer"]
    subject = _scope_token(rig)
    assertion = _assertion(rig)  # one fixed jti
    status, _ = issuer.exchange(_form(subject, assertion))
    assert status == 200
    status, body = issuer.exchange(_form(subject, assertion))
    assert status == 401 and body["error"] == "invalid_client"
    assert len(rig["stub"].mints) == 1  # the replay never minted


def test_concurrent_assertion_replay_mints_once(rig):
    issuer = rig["issuer"]
    form = _form(_scope_token(rig), _assertion(rig))
    results: list[tuple[int, dict]] = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        results.append(issuer.exchange(form))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert len(results) == 8
    assert sum(1 for s, _ in results if s == 200) == 1
    assert all(s == 401 for s, _ in results if s != 200)
    assert len(rig["stub"].mints) == 1


def _broken_issuance_issuer(rig, tmp_path):
    parent = tmp_path / "broken"
    parent.mkdir()
    issuance = parent / "issuance.jsonl"
    issuance.mkdir()  # a directory where the audit file should be => write fails
    return server.FixerIssuer(
        rig["jwks_path"], _public_pem(rig["gateway_key"]),
        client_id=CLIENT_ID, assertion_audience=ASSERTION_AUD,
        github=rig["stub"], issuance_file=issuance,
    )


def test_audit_write_failure_revokes_minted_token(rig, tmp_path):
    issuer = _broken_issuance_issuer(rig, tmp_path)
    status, body = issuer.exchange(_form(_scope_token(rig), _assertion(rig)))
    assert status == 500 and body["error"] == "server_error"
    assert len(rig["stub"].mints) == 1
    token = rig["stub"].mints[0]["token"]
    assert rig["stub"].revoked == [token]  # cleaned up, not left live
    assert issuer._pending == []


def test_audit_failure_with_failed_cleanup_keeps_retry_job(rig, tmp_path):
    issuer = _broken_issuance_issuer(rig, tmp_path)
    rig["stub"].fail_revokes = 1  # the cleanup revocation also fails
    status, body = issuer.exchange(_form(_scope_token(rig), _assertion(rig)))
    assert status == 500 and body["error"] == "server_error"
    assert len(rig["stub"].mints) == 1
    assert rig["stub"].revoked == []
    assert len(issuer._pending) == 1  # job retained so the revoker retries


def test_token_response_has_anti_caching_headers(rig):
    srv = server.serve(rig["issuer"])
    try:
        form = _form(_scope_token(rig), _assertion(rig))
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_port}/token",
            data=urllib.parse.urlencode(form).encode(), method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            assert resp.headers.get("Cache-Control") == "no-store"
            assert resp.headers.get("Pragma") == "no-cache"
            assert json.loads(resp.read())["access_token"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_existing_wide_modes_are_tightened(rig, tmp_path):
    for file_mode in (0o644, 0o666):
        parent = tmp_path / f"wide-{oct(file_mode)}"
        parent.mkdir()
        parent.chmod(0o755)
        issuance = parent / "issuance.jsonl"
        issuance.write_text("")
        issuance.chmod(file_mode)
        issuer = server.FixerIssuer(
            rig["jwks_path"], _public_pem(rig["gateway_key"]),
            client_id=CLIENT_ID, assertion_audience=ASSERTION_AUD,
            github=rig["stub"], issuance_file=issuance,
        )
        # Owned wide paths are tightened before use, not silently trusted.
        assert stat.S_IMODE(parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(issuance.stat().st_mode) == 0o600
        status, _ = issuer.exchange(_form(_scope_token(rig), _assertion(rig)))
        assert status == 200
        assert stat.S_IMODE(issuance.stat().st_mode) == 0o600
        assert stat.S_IMODE(parent.stat().st_mode) == 0o700


# -- re-review: replay leeway window and state-write failure -----------------


def test_replay_refused_inside_expiry_leeway(rig, tmp_path):
    # The verifier accepts an assertion until exp + leeway; the replay entry
    # must survive that whole window. Cross exp (via the injectable clock)
    # while still inside the leeway and the identical assertion is refused.
    real_now = int(time.time())
    holder = {"now": real_now}
    issuer = server.FixerIssuer(
        rig["jwks_path"], _public_pem(rig["gateway_key"]),
        client_id=CLIENT_ID, assertion_audience=ASSERTION_AUD,
        github=rig["stub"], issuance_file=tmp_path / "leeway" / "issuance.jsonl",
        clock=lambda: holder["now"],
    )
    subject = _scope_token(rig)  # safely live (exp = real_now + 900)
    assertion = _assertion(rig, exp=real_now + 2)  # short exp
    form = _form(subject, assertion)
    status, _ = issuer.exchange(form)
    assert status == 200
    # Past exp (2) but inside exp + leeway (12); real time is still within leeway.
    holder["now"] = real_now + 5
    status, body = issuer.exchange(form)
    assert status == 401 and body["error"] == "invalid_client"
    assert len(rig["stub"].mints) == 1  # the leeway-window replay never minted


def _no_space(*args, **kwargs):
    raise OSError(28, "No space left on device")


def test_state_write_failure_revokes_minted_token(rig, monkeypatch):
    monkeypatch.setattr(server.tempfile, "mkstemp", _no_space)
    status, body = rig["issuer"].exchange(_form(_scope_token(rig), _assertion(rig)))
    assert status == 500 and body["error"] == "server_error"
    assert len(rig["stub"].mints) == 1
    token = rig["stub"].mints[0]["token"]
    assert rig["stub"].revoked == [token]  # cleaned up, not left live
    assert rig["issuer"]._pending == []


def test_state_write_failure_with_failed_cleanup_keeps_retry_job(rig, monkeypatch):
    monkeypatch.setattr(server.tempfile, "mkstemp", _no_space)
    rig["stub"].fail_revokes = 1  # the cleanup revocation also fails
    status, body = rig["issuer"].exchange(_form(_scope_token(rig), _assertion(rig)))
    assert status == 500 and body["error"] == "server_error"
    assert len(rig["stub"].mints) == 1
    assert rig["stub"].revoked == []
    assert len(rig["issuer"]._pending) == 1  # kept in memory so the revoker retries


def test_state_write_failure_wakes_idle_revoker(rig, tmp_path, monkeypatch):
    # PR #86 review P3: this regression relies on the production wake only.
    # The worker is proven idle (blocked in its indefinite no-work wait)
    # before the exchange, only the initial cleanup revocation fails, and the
    # test never calls wake_revoker(): deleting the notify_all() on the
    # cleanup-failure path in server.py makes this test fail.
    holder = {"now": int(time.time())}
    stub = rig["stub"]
    issuer = server.FixerIssuer(
        rig["jwks_path"], _public_pem(rig["gateway_key"]),
        client_id=CLIENT_ID, assertion_audience=ASSERTION_AUD,
        github=stub, issuance_file=tmp_path / "wake" / "issuance.jsonl",
        clock=lambda: holder["now"],
    )
    monkeypatch.setattr(server.tempfile, "mkstemp", _no_space)
    stub.fail_revokes = 1  # only the cleanup revocation inside exchange fails
    issuer.start_revoker()
    try:
        assert issuer._revoker_idle.wait(timeout=5)  # demonstrably idle
        status, _ = issuer.exchange(_form(_scope_token(rig), _assertion(rig)))
        assert status == 500
        monkeypatch.undo()  # persistence recovers; the woken retry can persist
        assert stub.revoked_event.wait(timeout=10)
        assert stub.revoked == [stub.mints[0]["token"]]
        assert issuer._revoker_idle.wait(timeout=10)  # back to idle after retry
        assert issuer._pending == []
        assert issuer._thread.is_alive()
    finally:
        issuer.stop_revoker()

@pytest.mark.parametrize("length", ["-1", "abc", str(10**9)])
def test_bad_content_length_gets_400_without_reading_the_body(rig, length):
    import http.client

    httpd = server.make_server(rig["issuer"], "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
        conn.putrequest("POST", "/token")
        conn.putheader("Content-Length", length)
        conn.endheaders()
        assert conn.getresponse().status == 400
    finally:
        httpd.shutdown()
        httpd.server_close()
