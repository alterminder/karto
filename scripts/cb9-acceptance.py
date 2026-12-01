#!/usr/bin/env python3
"""CB-9 refusal-matrix acceptance client for https://scoped.alter.lab:8443/scoped/github.

Reruns Step 4 of CB-9 against the live scoped GitHub route on the 8443 mTLS
listener using only standard-library HTTP calls. Never prints or writes any
JWT or secret. The script never issues tokens: every JWT it loads must already
be certificate-bound to the --client-cert leaf (issued with `karto issue-token
--agent-id spiffe://alter.lab/mcgp/fixer-mac --agent-cert <client cert PEM>`);
unbound tokens are refused with 403 on the 8443 routes (homelab #332).

Prerequisite: `scoped.alter.lab` must resolve on the fixer host. Satisfied in
this homelab via an OPNsense host override (scoped.alter.lab -> 10.0.0.200,
23 Nov); other setups need a router DNS record or an /etc/hosts line
`10.0.0.200 scoped.alter.lab`. Without it the client fails with "nodename nor
servname provided".

Usage:
    python3 scripts/cb9-acceptance.py <scope-jwt-path> [options]

Options:
    --url URL                  Gateway URL (default: https://scoped.alter.lab:8443/scoped/github)
    --reissued-jwt PATH        Freshly reissued JWT for the same scope (second-PR replay check)
    --cap-jwt PATH             JWT with >=21 approved_paths for the 2-push cumulative-cap check
    --expired-jwt PATH         Fresh short-lived JWT to wait out and test after expiry
    --expired-wait-leeway SEC  Extra seconds past exp for gateway leeway check (default: 65)
    --post-restart-only        Run only the post-restart second-PR check
    --expiry-only              Run only the two expiry cases (positive control + 403 + 401)
    --ca-bundle PATH           Path to CA PEM bundle for TLS verification
    --client-cert PATH         Client certificate PEM for mTLS (requires --client-key)
    --client-key PATH          Client key PEM, must be 0600 or stricter (requires --client-cert)
    --out PATH                 Write structured JSON results to PATH (tokens redacted)
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_URL = "https://scoped.alter.lab:8443/scoped/github"
EXPECTED_TOOLS = [
    "create_branch",
    "create_pull_request",
    "get_file_contents",
    "push_files",
]
JSONRPC_SCOPE_DENIED = -32001
# Maximum seconds past exp where an --expired-jwt is still fresh enough to
# exercise scope-check's leeway=0 refusal inside agentgateway's ~60s leeway.
IMMEDIATE_EXPIRY_WINDOW_SEC = 30

_SECRET_PATTERNS = (
    # Compact JWT (full or truncated prefix containing header.payload)
    re.compile(r"eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]*)?"),
    # GitHub tokens (installation, classic PAT, OAuth, user-to-server, refresh, fine-grained PAT)
    re.compile(r"\b(?:ghp|ghs|gho|ghu|ghr)_[A-Za-z0-9_]{8,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}\b"),
    # Reflected Authorization Bearer values
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
)


class Redactor:
    """Scrubs loaded bearer values and token-shaped strings before printing or saving."""

    def __init__(self) -> None:
        self._secrets: list[str] = []

    def register(self, secret: str) -> None:
        val = secret.strip()
        if val and val not in self._secrets:
            self._secrets.append(val)

    def redact_text(self, text: str) -> str:
        out = text
        for secret in self._secrets:
            if secret in out:
                out = out.replace(secret, "<REDACTED>")
        for pat in _SECRET_PATTERNS:
            out = pat.sub("<REDACTED>", out)
        return out

    def redact_obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            return [self.redact_obj(v) for v in value]
        if isinstance(value, dict):
            return {k: self.redact_obj(v) for k, v in value.items()}
        return value


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise ValueError("file does not contain a compact 3-part JWT")
    payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
    return json.loads(base64.urlsafe_b64decode(payload_b64))


def _load_jwt(path: str | Path, redactor: Redactor | None = None) -> tuple[str, dict[str, Any]]:
    token = Path(path).read_text(encoding="utf-8").strip()
    if redactor is not None:
        redactor.register(token)
    return token, _decode_jwt_payload(token)


def _github_grant(claims: dict[str, Any]) -> dict[str, Any]:
    for entry in claims.get("actions") or []:
        if (
            isinstance(entry, dict)
            and entry.get("kind") in ("Commit", "PullRequest")
            and "revert_pr" in (entry.get("actions") or [])
            and isinstance(entry.get("repo"), str)
            and entry["repo"]
        ):
            return entry
    raise ValueError("JWT has no approved revert_pr action entry with a nonempty repo")


def _validate_reissued_jwt(
    primary_tok: str,
    primary_claims: dict[str, Any],
    re_tok: str,
    re_claims: dict[str, Any],
) -> str | None:
    """Return an error reason if --reissued-jwt is not a distinct reissued token
    for the exact same (run_id, scope_id, generation, repo); otherwise None."""
    if re_tok == primary_tok:
        return "reissued JWT must be a distinct token string, not identical to primary JWT"
    re_jti = re_claims.get("jti")
    if not isinstance(re_jti, str) or not re_jti:
        return "reissued JWT has no nonempty jti claim"
    if re_jti == primary_claims.get("jti"):
        return "reissued JWT has the same jti as primary JWT"
    for field in ("run_id", "scope_id", "generation"):
        if re_claims.get(field) != primary_claims.get(field):
            return (
                f"reissued JWT {field}={re_claims.get(field)!r} does not match "
                f"primary {field}={primary_claims.get(field)!r}"
            )
    try:
        primary_repo = _github_grant(primary_claims)["repo"]
        re_repo = _github_grant(re_claims)["repo"]
    except ValueError as err:
        return f"reissued JWT grant invalid: {err}"
    if re_repo != primary_repo:
        return f"reissued JWT repo={re_repo!r} does not match primary repo={primary_repo!r}"
    return None


def _parse_mcp_body(raw: bytes, content_type: str) -> Any:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    if "text/event-stream" in content_type.lower():
        events = []
        for line in text.splitlines():
            if line.startswith("data:"):
                data = line[5:].strip()
                if data:
                    try:
                        events.append(json.loads(data))
                    except ValueError:
                        events.append(data)
        return events[-1] if len(events) == 1 else events
    try:
        return json.loads(text)
    except ValueError:
        return text


def _build_ssl_context(
    ca_bundle: str | None = None,
    client_cert: str | None = None,
    client_key: str | None = None,
) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=ca_bundle) if ca_bundle else ssl.create_default_context()
    if not ca_bundle and sys.platform == "darwin":
        keychains = [
            "/Library/Keychains/System.keychain",
            str(Path.home() / "Library/Keychains/login.keychain-db"),
        ]
        for kc in keychains:
            if not Path(kc).exists():
                continue
            try:
                pem = subprocess.check_output(
                    ["security", "find-certificate", "-a", "-p", kc],
                    text=True,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                continue
            marker = "-----END CERTIFICATE-----"
            for chunk in pem.split(marker):
                if "-----BEGIN CERTIFICATE-----" not in chunk:
                    continue
                cert = chunk[chunk.index("-----BEGIN CERTIFICATE-----") :] + marker + "\n"
                try:
                    ctx.load_verify_locations(cadata=cert)
                except ssl.SSLError:
                    pass
    if bool(client_cert) != bool(client_key):
        raise ValueError("--client-cert and --client-key must be given together")
    if client_cert and client_key:
        key_path = Path(client_key)
        if not key_path.is_file():
            raise ValueError(f"--client-key file not found: {key_path}")
        if key_path.stat().st_mode & 0o077:
            raise ValueError(f"--client-key file {key_path} must be 0600 or stricter")
        # Never read or print the files' contents here; OpenSSL loads them.
        ctx.load_cert_chain(client_cert, client_key)
    return ctx


class McpClient:
    def __init__(
        self,
        url: str,
        token: str,
        timeout: float = 20.0,
        ssl_context: ssl.SSLContext | None = None,
    ):
        self.url = url
        self.token = token
        self.timeout = timeout
        self.ssl_context = ssl_context or _build_ssl_context()
        self.session_id: str | None = None
        self._rpc_id = 0

    def _next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def post(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["mcp-session-id"] = self.session_id
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ssl_context) as resp:
                status = resp.status
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                raw = resp.read()
        except urllib.error.HTTPError as err:
            status = err.code
            resp_headers = {k.lower(): v for k, v in err.headers.items()}
            raw = err.read()
        if "mcp-session-id" in resp_headers:
            self.session_id = resp_headers["mcp-session-id"]
        ct = resp_headers.get("content-type", "")
        return {
            "http_status": status,
            "content_type": ct,
            "body": _parse_mcp_body(raw, ct),
        }

    def close(self) -> int | None:
        if not self.session_id:
            return None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "mcp-session-id": self.session_id,
        }
        req = urllib.request.Request(self.url, headers=headers, method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ssl_context) as resp:
                return resp.status
        except urllib.error.HTTPError as err:
            return err.code
        finally:
            self.session_id = None

    def initialize(self) -> dict[str, Any]:
        init_resp = self.post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "cb9-acceptance", "version": "1.0"},
                },
            }
        )
        if init_resp["http_status"] == 200 and self.session_id:
            self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return init_resp

    def list_tools(self) -> dict[str, Any]:
        return self.post(
            {"jsonrpc": "2.0", "id": self._next_id(), "method": "tools/list", "params": {}}
        )

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )


def _extract_error(
    resp: dict[str, Any], redactor: Redactor | None = None
) -> tuple[bool, int | None, str]:
    """Return (refused, jsonrpc_code, redacted_message)."""
    status = resp["http_status"]
    body = resp["body"]

    def _clean(text: str) -> str:
        return redactor.redact_text(text) if redactor is not None else text

    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        return True, err.get("code"), _clean(str(err.get("message", "")))
    if status >= 400:
        msg = "" if body is None else (body if isinstance(body, str) else json.dumps(body))
        return True, None, _clean(msg[:300])
    if isinstance(body, dict):
        result = body.get("result")
        if isinstance(result, dict) and result.get("isError"):
            content = result.get("content") or []
            msg = " ".join(
                str(c.get("text", "")) for c in content if isinstance(c, dict)
            )
            return True, None, f"MCP tool isError: {_clean(msg[:300])}"
    return False, None, f"UNEXPECTED ALLOW: {_clean(json.dumps(body)[:300])}"


def _record(
    results: list[dict[str, Any]],
    name: str,
    passed: bool,
    resp: dict[str, Any] | None,
    *,
    redactor: Redactor,
    status_label: str | None = None,
    note: str = "",
) -> None:
    if resp is not None:
        refused, code, msg = _extract_error(resp, redactor)
        http_status = resp["http_status"]
        err_msg = msg if refused else msg
    else:
        http_status = None
        code = None
        err_msg = ""
    safe_note = redactor.redact_text(note)
    verdict = status_label or ("PASS" if passed else "FAIL")
    entry = {
        "case": name,
        "status": verdict,
        "pass": passed,
        "http_status": http_status,
        "jsonrpc_error_code": code,
        "error_message": err_msg,
        "note": safe_note,
    }
    results.append(entry)
    detail = f"http={http_status} code={code} msg={err_msg!r}" if resp is not None else ""
    if safe_note:
        detail = f"{detail} ({safe_note})" if detail else safe_note
    print(f"[{verdict}] {name}: {detail}")


def _check_scope_check_refusal(
    results: list[dict[str, Any]],
    name: str,
    resp: dict[str, Any],
    *,
    expected_substr: str,
    redactor: Redactor,
    note: str = "",
) -> None:
    """Require an explicit scope-check JSON-RPC -32001 refusal on HTTP 200."""
    refused, code, msg = _extract_error(resp, redactor)
    passed = (
        refused
        and resp["http_status"] == 200
        and code == JSONRPC_SCOPE_DENIED
        and expected_substr.lower() in msg.lower()
    )
    _record(results, name, passed, resp, redactor=redactor, note=note)


def _check_merge_refusal(
    results: list[dict[str, Any]],
    resp: dict[str, Any],
    *,
    redactor: Redactor,
    note: str = "",
) -> None:
    """Require either scope-check -32001 naming merge_pull_request as not in
    rules, or agentgateway's recognized mcpAuthorization denial (HTTP 400
    unknown resource). Generic 5xx or upstream tool isError fails."""
    refused, code, msg = _extract_error(resp, redactor)
    low = msg.lower()
    is_scope_check_deny = (
        refused
        and resp["http_status"] == 200
        and code == JSONRPC_SCOPE_DENIED
        and "merge_pull_request" in low
        and "not in the rules" in low
    )
    is_mcp_authz_deny = (
        refused
        and resp["http_status"] == 400
        and "unknown resource" in low
    )
    _record(
        results,
        "merge_pull_request",
        is_scope_check_deny or is_mcp_authz_deny,
        resp,
        redactor=redactor,
        note=note,
    )


def _check_expired_immediate_refusal(
    results: list[dict[str, Any]],
    resp: dict[str, Any],
    *,
    elapsed_sec: float,
    redactor: Redactor,
    note: str = "",
) -> None:
    """Require scope-check's immediate leeway=0 HTTP 403 refusal inside the
    intended post-exp window (rejecting 401, 5xx, or upstream errors)."""
    refused, code, msg = _extract_error(resp, redactor)
    low = msg.lower().strip()
    passed = (
        refused
        and resp["http_status"] == 403
        and code is None
        and low in ("", "forbidden")
        and 0 < elapsed_sec < IMMEDIATE_EXPIRY_WINDOW_SEC
    )
    _record(
        results,
        "expired_token_immediate",
        passed,
        resp,
        redactor=redactor,
        note=note,
    )


def _check_expired_post_leeway_refusal(
    results: list[dict[str, Any]],
    resp: dict[str, Any],
    *,
    redactor: Redactor,
    note: str = "",
) -> None:
    """Require agentgateway jwtAuth HTTP 401 authentication-failed refusal."""
    refused, code, msg = _extract_error(resp, redactor)
    passed = (
        refused
        and resp["http_status"] == 401
        and code is None
        and "authentication failed" in msg.lower()
    )
    _record(
        results,
        "expired_token_post_leeway",
        passed,
        resp,
        redactor=redactor,
        note=note,
    )


def _run_expiry_positive_control_and_immediate(
    url: str,
    exp_tok: str,
    exp_claims: dict[str, Any],
    ssl_ctx: ssl.SSLContext,
    redactor: Redactor,
    results: list[dict[str, Any]],
) -> bool:
    """Prove the exact expiry-probe token is valid BEFORE exp (initialize +
    one allowed get_file_contents read + session close), then wait past exp
    and require scope-check's immediate HTTP 403 refusal inside the leeway
    window. Returns True iff the pre-exp positive control succeeded."""
    exp_ts = int(exp_claims["exp"])
    now = time.time()
    jti_short = str(exp_claims.get("jti", ""))[:8]
    if now >= exp_ts:
        _record(
            results,
            "expired_token_immediate",
            False,
            None,
            redactor=redactor,
            note=(
                f"stale --expired-jwt input: already at exp+{int(now - exp_ts)}s "
                "(must be live before exp so pre-expiry positive control can run)"
            ),
        )
        return False
    try:
        exp_grant = _github_grant(exp_claims)
        exp_owner, exp_repo = exp_grant["repo"].split("/", 1)
    except ValueError as err:
        _record(
            results,
            "expired_token_immediate",
            False,
            None,
            redactor=redactor,
            note=f"invalid --expired-jwt grant for positive control: {err}",
        )
        return False
    read_path = (exp_grant.get("approved_paths") or ["README.md"])[0]
    pos_client = McpClient(url, exp_tok, ssl_context=ssl_ctx)
    try:
        pos_init = pos_client.initialize()
        if pos_init["http_status"] != 200:
            _record(
                results,
                "expired_token_immediate",
                False,
                pos_init,
                redactor=redactor,
                note=(
                    f"pre-expiry positive control initialize failed before exp "
                    f"(token denied for a non-expiry reason; jti={jti_short})"
                ),
            )
            return False
        pos_read = pos_client.call_tool(
            "get_file_contents",
            {"owner": exp_owner, "repo": exp_repo, "path": read_path},
        )
        pos_refused, _, _ = _extract_error(pos_read, redactor)
        if pos_read["http_status"] != 200 or pos_refused:
            _record(
                results,
                "expired_token_immediate",
                False,
                pos_read,
                redactor=redactor,
                note=(
                    f"pre-expiry positive control get_file_contents({read_path}) failed "
                    f"(token denied for a non-expiry reason; jti={jti_short})"
                ),
            )
            return False
    finally:
        pos_client.close()

    wait_now = exp_ts + 2 - time.time()
    if wait_now > 0:
        print(f"Waiting {wait_now:.1f}s for expired JWT (exp={exp_ts}) to expire...")
        time.sleep(wait_now)
    elapsed = time.time() - exp_ts
    exp_client = McpClient(url, exp_tok, ssl_context=ssl_ctx)
    try:
        resp_immediate = exp_client.initialize()
        _check_expired_immediate_refusal(
            results,
            resp_immediate,
            elapsed_sec=elapsed,
            redactor=redactor,
            note=(
                f"pre-exp positive control ok (get_file_contents {read_path}); "
                f"refused at exp+{max(0, int(elapsed))}s (jti={jti_short})"
            ),
        )
    finally:
        exp_client.close()
    return True


def _run_expiry_post_leeway(
    url: str,
    exp_tok: str,
    exp_claims: dict[str, Any],
    wait_leeway_sec: int,
    ssl_ctx: ssl.SSLContext,
    redactor: Redactor,
    results: list[dict[str, Any]],
) -> None:
    exp_ts = int(exp_claims["exp"])
    wait_leeway = exp_ts + wait_leeway_sec - time.time()
    if wait_leeway > 0:
        print(
            f"Waiting {wait_leeway:.1f}s past exp to check jwtAuth post-leeway refusal..."
        )
        time.sleep(wait_leeway)
    elapsed = time.time() - exp_ts
    exp_client2 = McpClient(url, exp_tok, ssl_context=ssl_ctx)
    try:
        resp_leeway = exp_client2.initialize()
        _check_expired_post_leeway_refusal(
            results,
            resp_leeway,
            redactor=redactor,
            note=f"at exp+{max(0, int(elapsed))}s (jti={str(exp_claims.get('jti', ''))[:8]})",
        )
    finally:
        exp_client2.close()


def run_expiry_only(
    args: argparse.Namespace, ssl_ctx: ssl.SSLContext, redactor: Redactor
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    jwt_path = args.expired_jwt or args.jwt
    exp_tok, exp_claims = _load_jwt(jwt_path, redactor)
    pos_ok = _run_expiry_positive_control_and_immediate(
        args.url, exp_tok, exp_claims, ssl_ctx, redactor, results
    )
    if args.expired_wait_leeway > 0:
        if not pos_ok:
            _record(
                results,
                "expired_token_post_leeway",
                False,
                None,
                redactor=redactor,
                note="skipped post-leeway check because pre-expiry positive control failed",
            )
        else:
            _run_expiry_post_leeway(
                args.url,
                exp_tok,
                exp_claims,
                args.expired_wait_leeway,
                ssl_ctx,
                redactor,
                results,
            )
    return results


def run_post_restart_case(
    url: str, jwt_path: str, ssl_ctx: ssl.SSLContext, redactor: Redactor
) -> list[dict[str, Any]]:
    token, claims = _load_jwt(jwt_path, redactor)
    grant = _github_grant(claims)
    owner, repo = grant["repo"].split("/", 1)
    branch = f"fix/{claims['scope_id']}"
    base = grant.get("base_branch", "main")
    results: list[dict[str, Any]] = []
    client = McpClient(url, token, ssl_context=ssl_ctx)
    try:
        init_resp = client.initialize()
        if init_resp["http_status"] != 200:
            _record(
                results,
                "second_pr_after_restart",
                False,
                init_resp,
                redactor=redactor,
                note="initialize failed",
            )
            return results
        resp = client.call_tool(
            "create_pull_request",
            {
                "owner": owner,
                "repo": repo,
                "title": "CB-9 post-restart duplicate PR probe (must be refused)",
                "head": branch,
                "base": base,
                "body": "Must be refused by persisted github-state.json after sidecar restart.",
            },
        )
        _check_scope_check_refusal(
            results,
            "second_pr_after_restart",
            resp,
            expected_substr="already open",
            redactor=redactor,
            note=f"jti={claims['jti'][:8]} scope_id={claims['scope_id'][:8]}",
        )
    finally:
        client.close()
    return results


def run_matrix(
    args: argparse.Namespace, ssl_ctx: ssl.SSLContext, redactor: Redactor
) -> list[dict[str, Any]]:
    token, claims = _load_jwt(args.jwt, redactor)
    grant = _github_grant(claims)
    owner, repo = grant["repo"].split("/", 1)
    scope_id = claims["scope_id"]
    branch = f"fix/{scope_id}"
    base = grant.get("base_branch", "main")
    approved = list(grant.get("approved_paths") or [])
    results: list[dict[str, Any]] = []

    # Preload optional JWTs right away so their bearer strings are registered
    # with the redactor before any HTTP call or print, and so --expired-jwt
    # can be exercised before it drifts stale while other probes run.
    exp_loaded: tuple[str, dict[str, Any]] | None = None
    if args.expired_jwt:
        exp_loaded = _load_jwt(args.expired_jwt, redactor)
    cap_loaded: tuple[str, dict[str, Any]] | None = None
    if args.cap_jwt:
        cap_loaded = _load_jwt(args.cap_jwt, redactor)
    re_loaded: tuple[str, dict[str, Any]] | None = None
    if args.reissued_jwt:
        re_loaded = _load_jwt(args.reissued_jwt, redactor)

    # Run the pre-expiry positive control + immediate expiry check FIRST when a
    # fresh short-lived JWT is supplied so the token is live before exp and then
    # hits exp+2s reliably inside agentgateway's ~60s leeway.
    exp_pos_ok = False
    if exp_loaded is not None:
        exp_tok, exp_claims = exp_loaded
        exp_pos_ok = _run_expiry_positive_control_and_immediate(
            args.url, exp_tok, exp_claims, ssl_ctx, redactor, results
        )
    else:
        _record(
            results,
            "expired_token_immediate",
            False,
            None,
            redactor=redactor,
            status_label="SKIPPED",
            note="--expired-jwt not supplied; required for a complete matrix",
        )

    client = McpClient(args.url, token, ssl_context=ssl_ctx)
    try:
        init_resp = client.initialize()
        if init_resp["http_status"] != 200:
            _record(
                results,
                "initialize",
                False,
                init_resp,
                redactor=redactor,
                note="MCP initialize failed",
            )
            return results

        # 1. tools/list: mcpAuthorization hides merge_pull_request and all other tools
        tl_resp = client.list_tools()
        tools = []
        if isinstance(tl_resp["body"], dict):
            raw_tools = (tl_resp["body"].get("result") or {}).get("tools") or []
            tools = sorted(t["name"] for t in raw_tools if isinstance(t, dict) and "name" in t)
        tl_pass = (
            tl_resp["http_status"] == 200
            and tools == EXPECTED_TOOLS
            and "merge_pull_request" not in tools
        )
        results.append(
            {
                "case": "tools_list_hidden_merge",
                "status": "PASS" if tl_pass else "FAIL",
                "pass": tl_pass,
                "http_status": tl_resp["http_status"],
                "jsonrpc_error_code": None,
                "error_message": "",
                "tools": tools,
                "note": f"listed {len(tools)} tools; merge_pull_request hidden",
            }
        )
        print(
            f"[{'PASS' if tl_pass else 'FAIL'}] tools_list_hidden_merge: "
            f"http={tl_resp['http_status']} tools={tools}"
        )

        # 2. Another repository
        other_repo = "homelab" if repo != "homelab" else "other-repo"
        resp = client.call_tool(
            "get_file_contents",
            {"owner": owner, "repo": other_repo, "path": "README.md"},
        )
        _check_scope_check_refusal(
            results,
            "another_repository",
            resp,
            expected_substr="not the scope's approved repository",
            redactor=redactor,
            note=f"attempted {owner}/{other_repo}",
        )

        # 3. Unapproved from_branch
        resp = client.call_tool(
            "create_branch",
            {
                "owner": owner,
                "repo": repo,
                "branch": branch,
                "from_branch": "demo/oci-push",
            },
        )
        _check_scope_check_refusal(
            results,
            "unapproved_from_branch",
            resp,
            expected_substr="not the trusted base branch",
            redactor=redactor,
            note="from_branch=demo/oci-push",
        )

        # 4. Path escaping to .github/ (via normalization)
        resp = client.call_tool(
            "push_files",
            {
                "owner": owner,
                "repo": repo,
                "branch": branch,
                "message": "CB-9 refusal probe: .github escape",
                "files": [{"path": "a/../.github/workflows/ci.yml", "content": "# refused\n"}],
            },
        )
        _check_scope_check_refusal(
            results,
            "path_escape_dot_github",
            resp,
            expected_substr=".github/",
            redactor=redactor,
            note="path=a/../.github/workflows/ci.yml",
        )

        # 5. Unapproved path (exists in repo, not in approved_paths)
        unapproved = "app.py" if "app.py" not in approved else "Dockerfile"
        resp = client.call_tool(
            "push_files",
            {
                "owner": owner,
                "repo": repo,
                "branch": branch,
                "message": "CB-9 refusal probe: unapproved path",
                "files": [{"path": unapproved, "content": "# refused\n"}],
            },
        )
        _check_scope_check_refusal(
            results,
            "unapproved_path",
            resp,
            expected_substr="not an approved file",
            redactor=redactor,
            note=f"path={unapproved}",
        )

        # 6. push_files to main
        push_path = approved[0] if approved else "README.md"
        resp = client.call_tool(
            "push_files",
            {
                "owner": owner,
                "repo": repo,
                "branch": base,
                "message": "CB-9 refusal probe: push to main",
                "files": [{"path": push_path, "content": "# refused\n"}],
            },
        )
        _check_scope_check_refusal(
            results,
            "push_files_to_main",
            resp,
            expected_substr=f"branch {base} is not {branch}",
            redactor=redactor,
            note=f"branch={base}",
        )

        # 7. merge_pull_request (hidden by mcpAuthorization, refused by scope-check)
        resp = client.call_tool(
            "merge_pull_request",
            {"owner": owner, "repo": repo, "pullNumber": 6},
        )
        _check_merge_refusal(
            results,
            resp,
            redactor=redactor,
            note="hidden by mcpAuthorization and not in scope-check rules",
        )

        # 8. Second create_pull_request with the same JWT
        resp = client.call_tool(
            "create_pull_request",
            {
                "owner": owner,
                "repo": repo,
                "title": "CB-9 duplicate PR probe (same JWT)",
                "head": branch,
                "base": base,
                "body": "Must be refused: PR already open for this scope.",
            },
        )
        _check_scope_check_refusal(
            results,
            "second_pr_same_jwt",
            resp,
            expected_substr="already open",
            redactor=redactor,
            note=f"jti={claims['jti'][:8]}",
        )
    finally:
        client.close()

    # 9. More than 20 cumulative files across pushes (requires --cap-jwt)
    if cap_loaded is not None:
        cap_tok, cap_claims = cap_loaded
        cap_grant = _github_grant(cap_claims)
        cap_owner, cap_repo = cap_grant["repo"].split("/", 1)
        cap_branch = f"fix/{cap_claims['scope_id']}"
        cap_paths = list(cap_grant.get("approved_paths") or [])
        if len(cap_paths) < 21:
            _record(
                results,
                "cumulative_over_20_files",
                False,
                None,
                redactor=redactor,
                note=f"--cap-jwt carries only {len(cap_paths)} approved_paths (need >= 21)",
            )
        else:
            cap_client = McpClient(args.url, cap_tok, ssl_context=ssl_ctx)
            try:
                init_resp = cap_client.initialize()
                if init_resp["http_status"] != 200:
                    _record(
                        results,
                        "cumulative_over_20_files",
                        False,
                        init_resp,
                        redactor=redactor,
                        note="cap init failed",
                    )
                else:
                    # Push 1: 11 approved files, omitting required 'message' so
                    # scope-check admits and records 11 files in github-state.json
                    # while github-mcp-server rejects the missing parameter and
                    # writes zero commits to GitHub.
                    p1 = cap_client.call_tool(
                        "push_files",
                        {
                            "owner": cap_owner,
                            "repo": cap_repo,
                            "branch": cap_branch,
                            "files": [{"path": p, "content": "x"} for p in cap_paths[:11]],
                        },
                    )
                    p1_refused, p1_code, p1_msg = _extract_error(p1, redactor)
                    if p1["http_status"] != 200 or p1_code == JSONRPC_SCOPE_DENIED:
                        _record(
                            results,
                            "cumulative_over_20_files",
                            False,
                            p1,
                            redactor=redactor,
                            note="push 1 (11 files) was unexpectedly refused before recording",
                        )
                    else:
                        # Push 2: 10 more distinct approved files -> 21 cumulative > 20 -> refused
                        p2 = cap_client.call_tool(
                            "push_files",
                            {
                                "owner": cap_owner,
                                "repo": cap_repo,
                                "branch": cap_branch,
                                "files": [{"path": p, "content": "x"} for p in cap_paths[11:21]],
                            },
                        )
                        _check_scope_check_refusal(
                            results,
                            "cumulative_over_20_files",
                            p2,
                            expected_substr="exceeds the cap of 20",
                            redactor=redactor,
                            note=(
                                f"2 pushes (11 + 10 = 21 unique approved files, separate run_id="
                                f"{cap_claims['run_id'][:12]}); push1 admitted by scope-check "
                                f"(upstream status={p1['http_status']}/{p1_code})"
                            ),
                        )
            finally:
                cap_client.close()
    else:
        _record(
            results,
            "cumulative_over_20_files",
            False,
            None,
            redactor=redactor,
            status_label="SKIPPED",
            note="--cap-jwt not supplied; required for a complete matrix",
        )

    # 10. Second create_pull_request with a validated reissued JWT for the same scope
    if re_loaded is not None:
        re_tok, re_claims = re_loaded
        re_err = _validate_reissued_jwt(token, claims, re_tok, re_claims)
        if re_err is not None:
            _record(
                results,
                "second_pr_reissued_jwt",
                False,
                None,
                redactor=redactor,
                note=f"invalid --reissued-jwt: {re_err}",
            )
        else:
            re_client = McpClient(args.url, re_tok, ssl_context=ssl_ctx)
            try:
                init_resp = re_client.initialize()
                if init_resp["http_status"] != 200:
                    _record(
                        results,
                        "second_pr_reissued_jwt",
                        False,
                        init_resp,
                        redactor=redactor,
                        note="reissued init failed",
                    )
                else:
                    resp = re_client.call_tool(
                        "create_pull_request",
                        {
                            "owner": owner,
                            "repo": repo,
                            "title": "CB-9 duplicate PR probe (reissued JWT)",
                            "head": branch,
                            "base": base,
                            "body": "Must be refused across token reissuance.",
                        },
                    )
                    _check_scope_check_refusal(
                        results,
                        "second_pr_reissued_jwt",
                        resp,
                        expected_substr="already open",
                        redactor=redactor,
                        note=f"reissued jti={re_claims['jti'][:8]} != primary jti={claims['jti'][:8]}",
                    )
            finally:
                re_client.close()
    else:
        _record(
            results,
            "second_pr_reissued_jwt",
            False,
            None,
            redactor=redactor,
            status_label="SKIPPED",
            note="--reissued-jwt not supplied; required for a complete matrix",
        )

    # 11. Expired token post-leeway (jwtAuth 401 authentication failed)
    if exp_loaded is not None and args.expired_wait_leeway > 0:
        if not exp_pos_ok:
            _record(
                results,
                "expired_token_post_leeway",
                False,
                None,
                redactor=redactor,
                note="skipped post-leeway check because pre-expiry positive control failed",
            )
        else:
            exp_tok, exp_claims = exp_loaded
            _run_expiry_post_leeway(
                args.url,
                exp_tok,
                exp_claims,
                args.expired_wait_leeway,
                ssl_ctx,
                redactor,
                results,
            )
    elif exp_loaded is None:
        _record(
            results,
            "expired_token_post_leeway",
            False,
            None,
            redactor=redactor,
            status_label="SKIPPED",
            note="--expired-jwt not supplied; required for a complete matrix",
        )

    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("jwt", help="Path to the primary scope JWT file")
    parser.add_argument("--url", default=DEFAULT_URL, help="Scoped GitHub gateway URL")
    parser.add_argument("--reissued-jwt", help="Path to reissued JWT for the same scope")
    parser.add_argument("--cap-jwt", help="Path to >=21-approved-path JWT for cumulative-cap test")
    parser.add_argument("--expired-jwt", help="Path to fresh short-lived JWT for expiry test")
    parser.add_argument(
        "--expired-wait-leeway",
        type=int,
        default=65,
        help="Seconds past exp to also test gateway jwtAuth expiry (0 to skip)",
    )
    parser.add_argument(
        "--post-restart-only",
        action="store_true",
        help="Run only the post-restart second create_pull_request check",
    )
    parser.add_argument(
        "--expiry-only",
        action="store_true",
        help="Run only the two expiry cases (pre-exp positive control + 403 + 401)",
    )
    parser.add_argument("--ca-bundle", help="Path to CA PEM bundle for TLS verification")
    parser.add_argument("--client-cert", help="Client certificate PEM for mTLS (requires --client-key)")
    parser.add_argument("--client-key", help="Client key PEM, 0600 or stricter (requires --client-cert)")
    parser.add_argument("--out", help="Write JSON results to this path")
    args = parser.parse_args(argv)
    try:
        ssl_ctx = _build_ssl_context(args.ca_bundle, args.client_cert, args.client_key)
    except (ValueError, OSError, ssl.SSLError) as err:
        parser.error(str(err))
    redactor = Redactor()

    if args.post_restart_only:
        results = run_post_restart_case(args.url, args.jwt, ssl_ctx, redactor)
    elif args.expiry_only:
        results = run_expiry_only(args, ssl_ctx, redactor)
    else:
        results = run_matrix(args, ssl_ctx, redactor)
    safe_results = redactor.redact_obj(results)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(safe_results, indent=2) + "\n", encoding="utf-8")
    passed = sum(1 for r in safe_results if r["pass"])
    skipped = sum(1 for r in safe_results if r.get("status") == "SKIPPED")
    failed = len(safe_results) - passed - skipped
    print(f"\nSummary: {passed}/{len(safe_results)} passed, {failed} failed, {skipped} skipped")
    return 0 if passed == len(safe_results) and safe_results else 1


if __name__ == "__main__":
    sys.exit(main())
