"""The fixer issuer: RFC 8693 token exchange for GitHub behind agentgateway.

``POST /token`` is the credential broker of [credential brokering](../../docs/design/credential-brokering.md):
the fixing agent holds only a scope JWT, agentgateway exchanges that JWT here
for a repository-scoped GitHub App installation token, and injects only the
token it gets back upstream. The agent never holds a GitHub credential.

The endpoint, in order:

1. Authenticates the gateway with ``private_key_jwt`` (RFC 7523): a client
   assertion signed by the gateway's key, ``iss`` = ``sub`` = the configured
   client id, ``aud`` = this endpoint's URL. Any other client is refused, and
   each ``(client_id, jti)`` is consumed through ``exp`` plus the verifier's
   expiry leeway — the whole window the assertion is accepted — so an identical
   assertion cannot mint twice. The verified client id is recorded as the
   RFC 8693 actor.
2. Verifies ``subject_token``: the scope JWT, ES256 against the scope issuer's
   JWKS, ``iss=karto-scope-issuer``, ``aud=agentgateway``, leeway 0, ``exp``
   respected. It must carry an approved ``revert_pr`` action with a nonempty
   ``repo`` from the signed scope (never tool arguments or OAuth ``resource``
   parameters).
3. Mints a GitHub App installation token restricted to that one repository
   and the permissions the ``revert_pr`` action allows (contents and
   pull_requests write), through an injectable GitHub client.
4. Answers RFC 8693 with ``expires_in`` no later than the scope token's ``exp``.
5. Appends one line per issuance to ``issuance.jsonl`` (0600): scope id, jti,
   subject, actor, repository, permissions, the SHA-256 fingerprint (first 12
   hex characters) and iat/exp. Never the token.
6. Revokes the installation token (``DELETE /installation/token``) when the
   scope token expires; GitHub's own lifetime is one hour. Revocation jobs are
   persisted in a separate 0600 state file (the only place the raw token lives)
   and reloaded on start, so a restart still revokes every token. A transient
   GitHub error keeps the job and retries with bounded backoff; the revoker
   thread never dies. Token responses carry ``Cache-Control: no-store`` and
   ``Pragma: no-cache`` (RFC 6749 5.1).

GitHub calls go through ``GitHubClient`` so tests use a stub and make no real
GitHub calls. ``GitHubAppClient`` is the production implementation (App JWT ->
installation lookup -> scoped access token). No homelab or GitHub settings are
changed here; this is the issuer only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

ISS = "karto-scope-issuer"
AUD = "agentgateway"
GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
JWT_TYPE = "urn:ietf:params:oauth:token-type:jwt"
ACCESS_TYPE = "urn:ietf:params:oauth:token-type:access_token"
# A token-exchange form is two JWTs plus a few fields; 64 KiB is generous.
MAX_BODY = 64 * 1024
# The only GitHub action class the scope signs (action_targets.py): a revert
# PR needs contents and pull_requests write, and nothing else.
ACTION_PERMISSIONS = {"revert_pr": {"contents": "write", "pull_requests": "write"}}
GITHUB_KINDS = ("Commit", "PullRequest")
# Bounded exponential backoff (seconds) between revocation retries.
MAX_REVOKE_BACKOFF = 60
# Clock leeway (seconds) for client-assertion expiry. Replay entries are kept
# through exp + this leeway, the whole window the verifier accepts an assertion.
ASSERTION_LEEWAY = 10


def _secure_path(path: Path, *, directory: bool) -> None:
    """Ensure an existing path is private (0700 dir / 0600 file). ``os.open``
    and ``mkdir`` only set the mode when creating, so a pre-existing wider mode
    would otherwise survive. Tighten it when this process owns it; refuse a
    wider mode owned by someone else rather than silently trusting it."""
    if not path.exists() or (not directory and path.is_dir()):
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    want = 0o700 if directory else 0o600
    if mode & ~want:
        if path.stat().st_uid != os.getuid():
            raise PermissionError(
                f"{path} has unsafe mode {oct(mode)} and is not owned by this process"
            )
        path.chmod(want)


class GitHubClient(Protocol):
    """The injectable GitHub boundary. ``create_installation_token`` returns
    ``(token, expires_at_epoch)``; ``revoke_installation_token`` revokes one."""

    def create_installation_token(self, repo: str, permissions: dict[str, str]) -> tuple[str, int]:
        ...

    def revoke_installation_token(self, token: str) -> None:
        ...


class GitHubAppClient:
    """Production GitHub client: authenticate as the App, find the repo's
    installation, mint a repository- and permission-scoped installation token,
    and revoke it. Uses only the standard library against the GitHub REST API."""

    def __init__(self, app_id: str, app_key_pem: bytes, *, api_base: str = "https://api.github.com", clock=time.time):
        self.app_id = str(app_id)
        self._key = serialization.load_pem_private_key(app_key_pem, password=None)
        self.api_base = api_base.rstrip("/")
        self.clock = clock

    def _app_jwt(self) -> str:
        now = int(self.clock())
        return jwt.encode({"iss": self.app_id, "iat": now - 60, "exp": now + 600}, self._key, algorithm="RS256")

    def _request(self, method: str, path: str, token: str, body: dict | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.api_base + path, data=data, method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
        return json.loads(payload) if payload else None

    def create_installation_token(self, repo: str, permissions: dict[str, str]) -> tuple[str, int]:
        owner, _, name = repo.partition("/")
        installation = self._request("GET", f"/repos/{owner}/{name}/installation", self._app_jwt())
        result = self._request(
            "POST", f"/app/installations/{installation['id']}/access_tokens", self._app_jwt(),
            {"repositories": [name], "permissions": permissions},
        )
        expires_at = datetime.fromisoformat(result["expires_at"].replace("Z", "+00:00")).timestamp()
        return result["token"], int(expires_at)

    def revoke_installation_token(self, token: str) -> None:
        self._request("DELETE", "/installation/token", token)


class ExchangeError(Exception):
    """An RFC 8693 error response: ``status``, ``error`` and a description."""

    def __init__(self, status: int, error: str, description: str):
        super().__init__(description)
        self.status = status
        self.error = error
        self.description = description


class FixerIssuer:
    """The exchange endpoint logic, independent of the HTTP transport so tests
    can drive ``exchange`` directly with a stub GitHub client."""

    def __init__(
        self,
        jwks_file: str | Path,
        gateway_key_pem: bytes,
        *,
        client_id: str,
        assertion_audience: str,
        github: GitHubClient,
        issuance_file: str | Path,
        state_file: str | Path | None = None,
        issuer: str = ISS,
        audience: str = AUD,
        clock=time.time,
    ):
        data = json.loads(Path(jwks_file).read_bytes())
        entries = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError("jwks file has no keys list")
        self.keys = [(e.get("kid"), jwt.PyJWK(e)) for e in entries if isinstance(e, dict)]
        if not self.keys:
            raise ValueError("JWKS file has no usable keys")
        if any(
            key.algorithm_name != "ES256"
            or not isinstance(key.key, ec.EllipticCurvePublicKey)
            or not isinstance(key.key.curve, ec.SECP256R1)
            for _, key in self.keys
        ):
            raise ValueError("scope JWKS requires ES256 public keys on P-256")
        self.gateway_key = serialization.load_pem_public_key(gateway_key_pem)
        self.client_id = client_id
        self.assertion_audience = assertion_audience
        self.github = github
        self.issuer = issuer
        self.audience = audience
        self.clock = clock
        self.issuance_file = Path(issuance_file)
        self.issuance_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _secure_path(self.issuance_file.parent, directory=True)
        _secure_path(self.issuance_file, directory=False)
        # Revocation needs the raw token, so the durable job list lives in its
        # own 0600 state file (never in issuance.jsonl, which is fingerprint
        # only). It is reloaded on start so a restart still revokes every token.
        self.state_file = (
            Path(state_file)
            if state_file is not None
            else self.issuance_file.parent / (self.issuance_file.stem + "-revocations.json")
        )
        self.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _secure_path(self.state_file.parent, directory=True)
        self._pending: list[dict[str, Any]] = self._load_state()
        self.revocations: list[str] = []
        # Consumed (client_id, jti) -> assertion exp, for replay refusal.
        self._replay: dict[tuple[str, str], int] = {}
        self._cond = threading.Condition()
        # Set while the background revoker is blocked in its indefinite
        # no-work wait; lets a test prove the worker is idle before exercising
        # the cleanup-failure notification, which is that worker's only wake
        # source in that flow.
        self._revoker_idle = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _load_state(self) -> list[dict[str, Any]]:
        if not self.state_file.exists():
            return []
        _secure_path(self.state_file, directory=False)
        loaded = json.loads(self.state_file.read_bytes())
        if not isinstance(loaded, list):
            return []
        return [j for j in loaded if isinstance(j, dict) and "token" in j and "exp" in j]

    def _save_state(self) -> None:
        """Atomically persist the pending revocation jobs. Caller holds _cond."""
        data = json.dumps(self._pending, separators=(",", ":")).encode()
        fd, tmp = tempfile.mkstemp(dir=self.state_file.parent, prefix=".revocations-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, self.state_file)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # -- verification --------------------------------------------------------

    def _key(self, token: str) -> jwt.PyJWK:
        kid = jwt.get_unverified_header(token).get("kid")
        candidates = [k for key_kid, k in self.keys if key_kid == kid] if kid is not None else [k for _, k in self.keys]
        if len(candidates) != 1:
            raise jwt.InvalidTokenError("no unique JWKS key for the token")
        return candidates[0]

    def _verify_client(self, form: dict[str, str]) -> str:
        """RFC 7523 private_key_jwt: returns the verified client id (the actor)."""
        if form.get("grant_type") != GRANT:
            raise ExchangeError(400, "invalid_request", "grant_type must be token-exchange")
        if form.get("client_assertion_type") != ASSERTION_TYPE:
            raise ExchangeError(401, "invalid_client", "client_assertion_type must be jwt-bearer")
        if form.get("client_id") != self.client_id:
            raise ExchangeError(401, "invalid_client", "unknown client_id")
        assertion = form.get("client_assertion")
        if not assertion:
            raise ExchangeError(401, "invalid_client", "missing client_assertion")
        try:
            claims = jwt.decode(
                assertion, self.gateway_key, algorithms=["RS256"],
                audience=self.assertion_audience, issuer=self.client_id, leeway=ASSERTION_LEEWAY,
                options={"require": ["exp", "iss", "sub", "aud", "jti"]},
            )
        except Exception as error:
            raise ExchangeError(401, "invalid_client", f"client assertion refused: {type(error).__name__}") from error
        if claims.get("sub") != self.client_id:
            raise ExchangeError(401, "invalid_client", "client assertion sub must equal client_id")
        # Consume (client_id, jti) atomically through exp + leeway — the whole
        # window the verifier accepts the assertion — so an identical assertion
        # cannot mint twice, even replayed after exp but inside the leeway.
        key = (self.client_id, claims["jti"])
        with self._cond:
            now = int(self.clock())
            self._replay = {k: v for k, v in self._replay.items() if v > now}
            if key in self._replay:
                raise ExchangeError(401, "invalid_client", "client assertion replayed")
            self._replay[key] = int(claims["exp"]) + ASSERTION_LEEWAY
        return self.client_id

    def _verify_subject(self, form: dict[str, str]) -> dict[str, Any]:
        if form.get("subject_token_type") != JWT_TYPE:
            raise ExchangeError(400, "invalid_request", "subject_token_type must be jwt")
        token = form.get("subject_token")
        if not token:
            raise ExchangeError(400, "invalid_request", "missing subject_token")
        try:
            return jwt.decode(
                token, self._key(token), algorithms=["ES256"],
                audience=self.audience, issuer=self.issuer, leeway=0,
                options={"require": ["exp", "iss", "aud", "jti"]},
            )
        except Exception as error:
            raise ExchangeError(400, "invalid_request", f"subject token refused: {type(error).__name__}") from error

    @staticmethod
    def _approved_repo(claims: dict[str, Any]) -> str:
        """The one repository an approved revert_pr action allows, from the
        signed scope only. Refused when absent or ambiguous."""
        repos = set()
        for entry in claims.get("actions") or []:
            if not isinstance(entry, dict) or entry.get("kind") not in GITHUB_KINDS:
                continue
            if "revert_pr" not in (entry.get("actions") or []):
                continue
            repo = entry.get("repo")
            if isinstance(repo, str) and repo:
                repos.add(repo)
        if not repos:
            raise ExchangeError(400, "invalid_request", "no approved revert_pr action with a repository in the scope")
        if len(repos) != 1:
            raise ExchangeError(400, "invalid_request", "scope approves revert_pr on more than one repository")
        return repos.pop()

    # -- issuance ------------------------------------------------------------

    def _append_issuance(self, record: dict[str, Any]) -> None:
        _secure_path(self.issuance_file, directory=False)
        line = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
        fd = os.open(self.issuance_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)

    def exchange(self, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
        """One RFC 8693 exchange: (http status, response body). Raises nothing
        for a refused exchange; the error is the returned body."""
        try:
            actor = self._verify_client(form)
            claims = self._verify_subject(form)
            repo = self._approved_repo(claims)
        except ExchangeError as error:
            return error.status, {"error": error.error, "error_description": error.description}
        permissions = dict(ACTION_PERMISSIONS["revert_pr"])
        try:
            token, github_exp = self.github.create_installation_token(repo, permissions)
        except Exception as error:
            return 502, {"error": "server_error", "error_description": f"github mint failed: {type(error).__name__}"}
        now = int(self.clock())
        exp = min(int(github_exp), int(claims["exp"]))
        record = {
            "scope_id": claims.get("scope_id"),
            "jti": claims["jti"],
            "generation": claims.get("generation"),
            "sub": claims.get("sub"),
            "actor": actor,
            "repo": repo,
            "permissions": permissions,
            "fingerprint": hashlib.sha256(token.encode()).hexdigest()[:12],
            "iat": now,
            "exp": exp,
        }
        # Schedule durable revocation immediately after minting, BEFORE the
        # audit write, so a persistence or ledger failure can never leave a live
        # token with no revocation job. The raw token lives only in the state
        # file. The job is kept in memory first so a failed save still leaves a
        # recoverable retry, and both the save and the audit write share one
        # post-mint cleanup flow.
        job = {"token": token, "exp": exp, "attempts": 0, "next_retry": exp}
        with self._cond:
            self._pending.append(job)
        try:
            with self._cond:
                self._save_state()
                self._cond.notify_all()
            self._append_issuance(record)
        except Exception as error:
            # Persistence or audit failed: revoke the minted token now. If
            # cleanup itself fails, keep the job in memory, retry promptly and
            # wake the revoker so the token is not abandoned.
            try:
                self.github.revoke_installation_token(token)
            except Exception:
                with self._cond:
                    job["next_retry"] = now
                    self._cond.notify_all()
                return 500, {
                    "error": "server_error",
                    "error_description": f"issuance failed: {type(error).__name__}; revocation queued for retry",
                }
            with self._cond:
                if job in self._pending:
                    self._pending.remove(job)
                try:
                    self._save_state()
                except Exception:
                    pass  # token already revoked; in-memory job removed
            self.revocations.append(token)
            return 500, {"error": "server_error", "error_description": f"issuance failed: {type(error).__name__}"}
        return 200, {
            "access_token": token,
            "issued_token_type": ACCESS_TYPE,
            "token_type": "Bearer",
            "expires_in": max(0, exp - now),
        }

    # -- revocation ----------------------------------------------------------

    def revoke_due(self, now: int | None = None) -> int:
        """Revoke every job whose retry deadline has passed (a fresh job's
        deadline is its expiry). A failed revocation keeps its job and backs
        off; a succeeded one is removed and persisted. Returns the number
        revoked. Called by the background revoker and directly by tests."""
        now = int(self.clock() if now is None else now)
        with self._cond:
            due = [p for p in self._pending if p.get("next_retry", p["exp"]) <= now]
        revoked = 0
        for entry in due:
            try:
                self.github.revoke_installation_token(entry["token"])
            except Exception:
                with self._cond:
                    entry["attempts"] = entry.get("attempts", 0) + 1
                    entry["next_retry"] = now + min(MAX_REVOKE_BACKOFF, 2 ** entry["attempts"])
                    self._save_state()
                continue
            with self._cond:
                if entry in self._pending:
                    self._pending.remove(entry)
                self._save_state()
            self.revocations.append(entry["token"])
            revoked += 1
        return revoked

    def wake_revoker(self) -> None:
        """Nudge the background revoker to re-evaluate deadlines (tests advance
        the injectable clock then call this instead of waiting on wall time)."""
        with self._cond:
            self._cond.notify_all()

    def _revoker_loop(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                if self._pending:
                    delay = max(0.0, min(p.get("next_retry", p["exp"]) for p in self._pending) - self.clock())
                else:
                    delay = None
                    self._revoker_idle.set()
                self._cond.wait(timeout=delay)
                self._revoker_idle.clear()
            if self._stop.is_set():
                return
            try:
                self.revoke_due()
            except Exception:
                # The revoker must never die: a transient error (e.g. saving
                # state) backs off briefly and the loop retries.
                with self._cond:
                    self._cond.wait(timeout=1.0)

    def start_revoker(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._revoker_loop, name="fixer-revoker", daemon=True)
            self._thread.start()

    def stop_revoker(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


# -- HTTP transport ----------------------------------------------------------


def make_server(issuer: FixerIssuer, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/token":
                self.send_error(404)
                return
            # Checked before any read: this runs before authentication.
            length = self.headers.get("Content-Length") or "0"
            if not length.isdigit() or int(length) > MAX_BODY:
                self.send_error(400)
                return
            body = self.rfile.read(int(length)).decode()
            form = dict(urllib.parse.parse_qsl(body))
            status, payload = issuer.exchange(form)
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            # RFC 6749 5.1 (via RFC 8693 2.2): credential-bearing responses
            # must not be cached.
            self.send_header("Cache-Control", "no-store")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return ThreadingHTTPServer((host, port), Handler)


def serve(issuer: FixerIssuer, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """Start the HTTP endpoint in a daemon thread; returns the bound server
    (``server_port`` is the real port when 0 was requested)."""
    server = make_server(issuer, host, port)
    threading.Thread(target=server.serve_forever, name="fixer-issuer", daemon=True).start()
    return server


def main() -> None:
    ap = argparse.ArgumentParser(description="Fixer issuer: RFC 8693 GitHub token exchange")
    ap.add_argument("--jwks", required=True, help="scope issuer JWKS file (jwks.json)")
    ap.add_argument("--gateway-key", required=True, help="the gateway's PUBLIC key PEM (private_key_jwt)")
    ap.add_argument("--client-id", default="agentgateway-fixer")
    ap.add_argument("--assertion-audience", required=True, help="this endpoint's URL, e.g. https://fixer-issuer.karto.svc:8443/token")
    ap.add_argument("--app-id", required=True, help="GitHub App id")
    ap.add_argument("--app-key", required=True, help="GitHub App private key PEM file")
    ap.add_argument("--issuance", required=True, help="issuance.jsonl path (0600, never the token)")
    ap.add_argument("--state", default=None, help="durable revocation state file (0600, holds the token; defaults beside --issuance)")
    ap.add_argument("--issuer", default=ISS)
    ap.add_argument("--audience", default=AUD)
    ap.add_argument("--api-base", default="https://api.github.com")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8443)
    args = ap.parse_args()
    github = GitHubAppClient(args.app_id, Path(args.app_key).read_bytes(), api_base=args.api_base)
    issuer = FixerIssuer(
        args.jwks, Path(args.gateway_key).read_bytes(),
        client_id=args.client_id, assertion_audience=args.assertion_audience,
        github=github, issuance_file=args.issuance, state_file=args.state,
        issuer=args.issuer, audience=args.audience,
    )
    issuer.start_revoker()
    server = make_server(issuer, args.host, args.port)
    print(f"fixer issuer listening on {args.host}:{server.server_port}/token", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        issuer.stop_revoker()
        server.server_close()


if __name__ == "__main__":
    main()