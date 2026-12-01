"""End-to-end: a real handoff bundle -> auto-mode token -> agentgateway
v1.7.0 (jwtAuth + coarse mcpAuthorization + extAuthz to karto scope-check)
-> stub MCP server. Skipped unless AGENTGATEWAY_BINARY points at the pinned
v1.7.0 binary, like the other runtime tests. The only write is the step 3
restart (pods_delete) against the stub: one delete per token, path pods only.
A full-client-session test covers the protocol verbs: server/discover in the
modern era, the GET stream and the closing DELETE in the legacy era."""

from __future__ import annotations

import asyncio
import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx2
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from mcp.shared.exceptions import MCPError

from karto import scope_issuer
from karto.scope_check import ScopeChecker, load_rules, make_server

from test_scope_issuer import ISS, AUD, pod_application_bundle, two_pod_bundle, write_policy

ROOT = Path(__file__).resolve().parents[1]
RULES_FILE = ROOT / "examples" / "scoped-gateway" / "scope-rules.yaml"
# mcpAuthorization sees the UNPREFIXED upstream tool name (the spike's
# rule); the extAuthz body carries the client-visible prefixed name, which
# is what the rules file matches. The coarse rule must list pods_delete too.
COARSE_RULE = (
    'has(jwt.scope_id) && (mcp.tool.name == "pods_get" '
    '|| mcp.tool.name == "resources_get" '
    '|| mcp.tool.name == "events_list" '
    '|| mcp.tool.name == "pods_delete")'
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_port(port: int, seconds: float = 20) -> None:
    end = time.time() + seconds
    while time.time() < end:
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise RuntimeError(f"port {port} never opened")


async def _call(url, token, tool, arguments):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with Client(StreamableHttpTransport(url, headers=headers)) as client:
            result = await client.call_tool(tool, arguments, raise_on_error=False)
            return "ALLOWED" if not result.is_error else "REFUSED"
    except Exception:
        return "REFUSED"  # a refused session or call raises on the client


async def _full_session(url, token, mode="auto", httpx_client_factory=None):
    """One whole streamable-HTTP session: open, one in-scope tool call,
    close. mode="auto" probes server/discover (the modern, stateless era);
    mode="legacy" pins the initialize handshake, which opens the GET SSE
    stream and ends with a DELETE."""
    headers = {"Authorization": f"Bearer {token}"}
    transport = StreamableHttpTransport(url, headers=headers, httpx_client_factory=httpx_client_factory)
    async with Client(transport, mode=mode) as client:
        result = await client.call_tool(
            "kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"},
            raise_on_error=False,
        )
        assert not result.is_error


class _DecisionCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@contextlib.contextmanager
def _gateway_stack(binary, jwks_path, checker=None, *, metadata_mode=True, authz_port=None):
    """The checker sidecar, the stub MCP server and agentgateway; yields
    (gateway url, work dir with agw.log, writes.log, seen_mode_header.log).
    Everything is stopped on exit."""
    checker_server = None
    if authz_port is None:
        assert checker is not None
        checker_server = make_server(checker, "127.0.0.1", 0)
        threading.Thread(target=checker_server.serve_forever, daemon=True).start()
        authz_port = checker_server.server_port
    work = Path(tempfile.mkdtemp(prefix="karto-scope-e2e-"))
    stub_port, gateway_port = _free_port(), _free_port()
    token_header = {"x-scope-token": "jwt.rawToken.unredacted()"}
    ext_http = {"addRequestHeaders": dict(token_header)}
    policies = {
        "jwtAuth": {"mode": "strict", "issuer": ISS, "audiences": [AUD],
                     "jwks": {"file": str(jwks_path)}},
        "mcpAuthorization": {"rules": [COARSE_RULE]},
        "extAuthz": {
            "host": f"127.0.0.1:{authz_port}",
            "protocol": {"http": ext_http},
            "includeRequestBody": {"maxRequestBytes": 65536},
            "failureMode": "deny",
        },
    }
    backend = {"mcp": {"prefixMode": "always", "failureMode": "failClosed",
                       "targets": [{"name": "kubernetes",
                                    "mcp": {"host": f"http://127.0.0.1:{stub_port}/mcp"}}]}}
    # One named MCP backend shared by every route: sessions are keyed by
    # backend id, so the initialize POST and the GET/DELETE must land on the
    # same backend instance.
    backend_ref = {"backend": "scoped-mcp"}
    if metadata_mode:
        ext_http["addRequestHeaders"]["x-scope-check-mode"] = "'metadata'"
        ext_http["metadata"] = {
            "allow": "json(response.body).allow",
            "denyBody": "json(response.body).denyBody",
        }
        policies["requestHeaderModifier"] = {"remove": ["x-scope-check-mode"]}
        policies["directResponse"] = {
            "conditional": [
                {
                    "condition": (
                        "has(extauthz.allow) && type(extauthz.allow) == bool "
                        "&& extauthz.allow == false && has(extauthz.denyBody) "
                        "&& type(extauthz.denyBody) == string && extauthz.denyBody != ''"
                    ),
                    "status": 200,
                    "headers": {"content-type": "'application/json'"},
                    "bodyExpression": "extauthz.denyBody",
                },
                {
                    "condition": "!(has(extauthz.allow) && type(extauthz.allow) == bool && extauthz.allow == true)",
                    "status": 403,
                    "body": "forbidden",
                },
            ]
        }
        # agentgateway v1.7.0 registers the extAuthz metadata expressions
        # (json(response.body)...) as route-level CEL attributes, so ANY route
        # carrying them buffers the whole upstream response before sending
        # headers (httpproxy maybe_buffer_response_body). A POST response ends
        # and flushes; the open GET SSE stream never ends, so the client hung
        # with no status at all (homelab #312, rolled back in #313). Keep the
        # metadata route POST-only; GET/DELETE take a plain fail-closed
        # extAuthz route where the checker decides the protocol verbs.
        protocol_policies = {
            "jwtAuth": policies["jwtAuth"],
            "mcpAuthorization": policies["mcpAuthorization"],
            "extAuthz": {
                "host": f"127.0.0.1:{authz_port}",
                "protocol": {"http": {"addRequestHeaders": dict(token_header)}},
                "includeRequestBody": {"maxRequestBytes": 65536},
                "failureMode": "deny",
            },
            "requestHeaderModifier": {"remove": ["x-scope-check-mode"]},
        }
        routes = [
            {"gateways": ["g"],
             "matches": [{"path": {"pathPrefix": "/mcp"}, "method": "POST"}],
             "policies": policies, "backends": [backend_ref]},
            {"gateways": ["g"],
             "matches": [{"path": {"pathPrefix": "/mcp"}}],
             "policies": protocol_policies, "backends": [backend_ref]},
        ]
    else:
        routes = [{"gateways": ["g"], "policies": policies, "backends": [backend_ref]}]
    config = {
        "config": {"adminAddr": "off", "statsAddr": "off", "readinessAddr": "off"},
        "gateways": {"g": {"port": gateway_port, "bindAddress": "127.0.0.1"}},
        "backends": [{"name": "scoped-mcp", **backend}],
        "routes": routes,
    }
    (work / "config.yaml").write_text(json.dumps(config))
    procs = []
    try:
        procs.append(subprocess.Popen(
            [
                sys.executable, "-m", "karto.stubs.scoped_writer",
                "--port", str(stub_port),
                "--write-log", str(work / "writes.log"),
                "--header-log", str(work / "seen_mode_header.log"),
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))
        _wait_port(stub_port)
        log = (work / "agw.log").open("w")
        procs.append(subprocess.Popen([binary, "-f", str(work / "config.yaml")], stdout=log, stderr=subprocess.STDOUT))
        _wait_port(gateway_port)
        yield f"http://127.0.0.1:{gateway_port}/mcp", work
    finally:
        for proc in procs:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if checker_server is not None:
            checker_server.shutdown()
            checker_server.server_close()


def _run_cases(url, work, cases):
    for label, tok, tool, arguments, want in cases:
        got = asyncio.run(_call(url, tok, tool, arguments))
        assert got == want, f"{label}: expected {want}, got {got}\n" + (work / "agw.log").read_text()[-800:]


def test_scoped_gateway_end_to_end(tmp_path):
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")

    bundle, _ = pod_application_bundle(tmp_path)
    key_path, jwks_path = scope_issuer.keygen(tmp_path / "keys")
    policy = write_policy(tmp_path)  # auto, namespaces [shop, argocd], reads only
    token, record, claims = scope_issuer.issue(
        bundle, scope_issuer.load_policy(policy), key_pem=key_path.read_bytes(),
        issuer=ISS, audience=AUD, subject="fixer",
    )
    assert token and record["decision"] == "issued"
    assert ("Pod", "shop", "checkout-7f9c") in {
        (r["kind"], r["namespace"], r["name"]) for r in claims["resources"]
    }

    checker = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE))
    with _gateway_stack(binary, jwks_path, checker) as (url, work):
        cases = [
            ("pod in the frozen path", token, "kubernetes_pods_get",
             {"namespace": "shop", "name": "checkout-7f9c"}, "ALLOWED"),
            ("pod outside the path", token, "kubernetes_pods_get",
             {"namespace": "shop", "name": "other-pod"}, "REFUSED"),
            ("Application action target in scope", token, "kubernetes_resources_get",
             {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
              "namespace": "argocd", "name": "checkout"}, "ALLOWED"),
            ("resource outside the scope", token, "kubernetes_resources_get",
             {"apiVersion": "v1", "kind": "Secret", "namespace": "shop", "name": "creds"}, "REFUSED"),
            ("namespace-wide events read with scoped resources", token, "kubernetes_events_list",
             {"namespace": "shop"}, "ALLOWED"),
            ("namespace-wide events read without scoped resources", token, "kubernetes_events_list",
             {"namespace": "default"}, "REFUSED"),
            ("in-scope pod without a token", None, "kubernetes_pods_get",
             {"namespace": "shop", "name": "checkout-7f9c"}, "REFUSED"),
            ("reads-only token cannot delete a path pod", token, "kubernetes_pods_delete",
             {"namespace": "shop", "name": "checkout-7f9c"}, "REFUSED"),
        ]
        _run_cases(url, work, cases)


def test_scoped_gateway_full_client_session(tmp_path):
    """Full client sessions produce no deny lines for the protocol traffic —
    server/discover (modern era), GET stream and DELETE session end (legacy
    era). The legacy session's DELETE must actually answer 202 (the SDK
    swallows close failures, so the checker's allow alone proves nothing),
    and a DELETE without a token is refused."""
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")

    bundle, _ = pod_application_bundle(tmp_path)
    key_path, jwks_path = scope_issuer.keygen(tmp_path / "keys")
    policy = write_policy(tmp_path)
    token, record, _ = scope_issuer.issue(
        bundle, scope_issuer.load_policy(policy), key_pem=key_path.read_bytes(),
        issuer=ISS, audience=AUD, subject="fixer",
    )
    assert token and record["decision"] == "issued"

    checker = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE))
    capture = _DecisionCapture()
    logger = logging.getLogger("karto.scope-check")
    previous_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(capture)
    delete_statuses = []

    async def _record_delete(response):
        if response.request.method == "DELETE":
            delete_statuses.append(response.status_code)

    def _recording_client(**kwargs):
        kwargs.setdefault("event_hooks", {}).setdefault("response", []).append(_record_delete)
        return httpx2.AsyncClient(**kwargs)

    try:
        with _gateway_stack(binary, jwks_path, checker) as (url, work):
            asyncio.run(_full_session(url, token))
            asyncio.run(_full_session(url, token, mode="legacy", httpx_client_factory=_recording_client))
            # A DELETE without a token never reaches the checker: the
            # gateway's jwtAuth refuses it.
            import http.client

            hostport, path = url.split("://", 1)[1].split("/", 1)
            host, port = hostport.split(":")
            conn = http.client.HTTPConnection(host, int(port), timeout=10)
            try:
                conn.request("DELETE", "/" + path)
                tokenless_delete = conn.getresponse().status
            finally:
                conn.close()
    finally:
        logger.removeHandler(capture)
        logger.setLevel(previous_level)
    lines = [r.getMessage() for r in capture.records]
    protocol_denies = [
        line for line in lines
        if line.startswith("deny") and (
            "GET" in line or "DELETE" in line or "HTTP method" in line
            or "server/discover" in line or "missing, truncated or oversized body" in line
        )
    ]
    audit = "\n".join(lines) + "\n--- agw.log ---\n" + (work / "agw.log").read_text()[-800:]
    assert not protocol_denies, audit
    # The legacy client's GET and DELETE reached the checker and were allowed.
    assert any(line.startswith("allow") and "reason=protocol stream" in line for line in lines), audit
    assert any(line.startswith("allow") and "reason=session end" in line for line in lines), audit
    # The actual DELETE answer the client saw: the pinned gateway answers
    # 202, and the SDK would have swallowed anything else as a warning.
    assert delete_statuses == [202], f"DELETE statuses {delete_statuses}\n{audit}"
    assert tokenless_delete in (401, 403), f"tokenless DELETE answered {tokenless_delete}\n{audit}"


def test_scoped_gateway_restart_end_to_end(tmp_path):
    """Step 3: an auto token with restart approved deletes one path pod;
    the second write with the same token and any out-of-scope pod refuse."""
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")

    bundle, _ = two_pod_bundle(tmp_path)
    key_path, jwks_path = scope_issuer.keygen(tmp_path / "keys")
    policy = write_policy(tmp_path, auto={"namespaces": ["shop"], "actions": ["restart"]})
    token, record, claims = scope_issuer.issue(
        bundle, scope_issuer.load_policy(policy), key_pem=key_path.read_bytes(),
        issuer=ISS, audience=AUD, subject="fixer",
    )
    assert token and record["decision"] == "issued" and record["reasons"] == []
    deployment = claims["actions"][0]
    assert deployment["kind"] == "Deployment" and deployment["actions"] == ["restart"]
    assert deployment["pods"] == ["shop/checkout-7f9c", "shop/checkout-abc12"]

    state_file = tmp_path / "used-jtis"
    checker = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE), state_file=state_file)
    with _gateway_stack(binary, jwks_path, checker) as (url, work):
        cases = [
            ("delete of a pod outside the approved pods", token, "kubernetes_pods_delete",
             {"namespace": "shop", "name": "other-pod"}, "REFUSED"),
            ("delete of a path pod name in another namespace", token, "kubernetes_pods_delete",
             {"namespace": "default", "name": "checkout-7f9c"}, "REFUSED"),
            ("first delete of a path pod (the restart)", token, "kubernetes_pods_delete",
             {"namespace": "shop", "name": "checkout-7f9c"}, "ALLOWED"),
            ("second delete with the same token", token, "kubernetes_pods_delete",
             {"namespace": "shop", "name": "checkout-abc12"}, "REFUSED"),
            ("read still allowed after the write", token, "kubernetes_pods_get",
             {"namespace": "shop", "name": "checkout-abc12"}, "ALLOWED"),
        ]
        _run_cases(url, work, cases)
        assert (work / "writes.log").read_text().splitlines() == ["shop/checkout-7f9c"]
    assert state_file.read_text().splitlines() == [claims["jti"]]


@pytest.mark.parametrize("client_mode", ["legacy", "auto"])
def test_scoped_gateway_refusal_keeps_session_alive(tmp_path, client_mode):
    """Drill bug #1: in ONE MCP session, an allowed delete, then an
    out-of-scope delete refused with HTTP 200 and a readable reason, then a
    replay delete with the same token refused and logged by scope-check, then
    a read — all without killing the session, and the writer sees only the one
    allowed delete. First the GET SSE stream must answer headers within ~2 s
    (homelab #312: the metadata-mode route hung body-less GETs)."""
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")

    bundle, _ = two_pod_bundle(tmp_path)
    key_path, jwks_path = scope_issuer.keygen(tmp_path / "keys")
    policy = write_policy(tmp_path, auto={"namespaces": ["shop"], "actions": ["restart"]})
    token, record, claims = scope_issuer.issue(
        bundle, scope_issuer.load_policy(policy), key_pem=key_path.read_bytes(),
        issuer=ISS, audience=AUD, subject="fixer",
    )
    assert token and record["decision"] == "issued"

    state_file = tmp_path / "used-jtis"
    checker = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE), state_file=state_file)
    capture = _DecisionCapture()
    logger = logging.getLogger("karto.scope-check")
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(capture)

    post_statuses = []
    delete_statuses = []

    async def _record_response(response):
        if response.request.method == "POST":
            post_statuses.append(response.status_code)
        elif response.request.method == "DELETE":
            delete_statuses.append(response.status_code)

    def _recording_client(**kwargs):
        kwargs.setdefault("event_hooks", {}).setdefault("response", []).append(_record_response)
        return httpx2.AsyncClient(**kwargs)

    async def _session_flow(url):
        headers = {"Authorization": f"Bearer {token}"}
        transport = StreamableHttpTransport(url, headers=headers, httpx_client_factory=_recording_client)
        async with Client(transport, mode=client_mode) as client:
            first = await client.call_tool(
                "kubernetes_pods_delete", {"namespace": "shop", "name": "checkout-7f9c"},
                raise_on_error=False,
            )
            assert not first.is_error

            with pytest.raises(MCPError) as out_of_scope_exc:
                await client.call_tool(
                    "kubernetes_pods_delete", {"namespace": "shop", "name": "other-pod"},
                    raise_on_error=False,
                )
            assert "shop/other-pod" in str(out_of_scope_exc.value)
            assert "not in the approved pods" in str(out_of_scope_exc.value)

            with pytest.raises(MCPError) as replay_exc:
                await client.call_tool(
                    "kubernetes_pods_delete", {"namespace": "shop", "name": "checkout-abc12"},
                    raise_on_error=False,
                )
            assert "already used" in str(replay_exc.value)

            read_after = await client.call_tool(
                "kubernetes_pods_get", {"namespace": "shop", "name": "checkout-abc12"},
                raise_on_error=False,
            )
            assert not read_after.is_error

    try:
        with _gateway_stack(binary, jwks_path, checker) as (url, work):
            # Homelab #312 regression: a Streamable-HTTP client that opens the
            # GET SSE stream on connect (agy) hung at "still connecting"
            # because the metadata-mode route never answered the GET. The
            # headers must arrive within ~2 s, before the one-session flow.
            probe_session = _initialize_raw(url, token)
            try:
                get_status, get_type = _get_sse_headers(url, token, probe_session)
            except OSError as err:
                pytest.fail(
                    f"GET SSE stream got no response headers within 2 s ({err}); "
                    "deploy-63 hang\n" + (work / "agw.log").read_text()[-800:]
                )
            assert get_status == 200, f"GET SSE answered {get_status}\n" + (work / "agw.log").read_text()[-800:]
            assert get_type and get_type.startswith("text/event-stream"), f"GET SSE content-type {get_type}"
            # The GET/DELETE route stays fail-closed: no token, or a body on
            # the GET, is refused without reaching the writer.
            assert _get_status(url) in (401, 403), "tokenless GET was not refused"
            assert _get_status(url, token, probe_session, body=b"{}") == 403, "GET with a body was not refused"
            asyncio.run(_session_flow(url))
            agw_log = (work / "agw.log").read_text()
            writes = (work / "writes.log").read_text().splitlines()
    finally:
        logger.removeHandler(capture)
        logger.setLevel(previous_level)

    lines = [r.getMessage() for r in capture.records]
    assert writes == ["shop/checkout-7f9c"], f"unexpected writes: {writes}"
    assert state_file.read_text().splitlines() == [claims["jti"]]
    # Every POST in the session returned 200 or 202 (never a session-killing 403).
    assert all(code in (200, 202) for code in post_statuses), post_statuses
    if client_mode == "legacy":
        assert delete_statuses == [202], delete_statuses
    # Both refusals reached scope-check and were logged.
    assert any(
        line.startswith("deny") and "tool=kubernetes_pods_delete" in line
        and "shop/other-pod" in line for line in lines
    ), lines
    assert any(
        line.startswith("deny") and "tool=kubernetes_pods_delete" in line
        and "already used" in line for line in lines
    ), lines
    assert "http::ext_authz" not in agw_log or "failed to evaluate" not in agw_log, agw_log


def _initialize_raw(url, token):
    """Raw POST initialize + notifications/initialized; returns the
    mcp-session-id the gateway assigned, for the GET SSE probe."""
    hostport, path = url.split("://", 1)[1].split("/", 1)
    host, port = hostport.split(":")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        init = {
            "jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "sse-probe", "version": "0"}},
        }
        conn.request("POST", "/" + path, body=json.dumps(init).encode(), headers=headers)
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 200, f"probe initialize answered {resp.status}"
        session_id = resp.getheader("mcp-session-id")
        assert session_id, "probe initialize carried no mcp-session-id"
        conn.request(
            "POST", "/" + path,
            body=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
            headers={**headers, "mcp-session-id": session_id},
        )
        resp = conn.getresponse()
        resp.read()
        assert resp.status in (200, 202), f"probe initialized answered {resp.status}"
        return session_id
    finally:
        conn.close()


def _get_sse_headers(url, token, session_id, timeout=2.0):
    """Open the server-to-client GET SSE stream and return (status,
    content-type) as soon as the response headers arrive. A timeout means
    the gateway never answered the GET (the homelab deploy-63 hang)."""
    hostport, path = url.split("://", 1)[1].split("/", 1)
    host, port = hostport.split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    try:
        conn.request("GET", "/" + path, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "text/event-stream",
            "mcp-session-id": session_id,
        })
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type")
    finally:
        conn.close()


def _get_status(url, token=None, session_id=None, body=None):
    """One whole GET answer (status only); for the fail-closed probes."""
    hostport, path = url.split("://", 1)[1].split("/", 1)
    host, port = hostport.split(":")
    headers = {"Accept": "text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if session_id:
        headers["mcp-session-id"] = session_id
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        conn.request("GET", "/" + path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


def _raw_post(url, token, rpc_obj, extra_headers=None):
    hostport, path = url.split("://", 1)[1].split("/", 1)
    host, port = hostport.split(":")
    body = json.dumps(rpc_obj).encode()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if extra_headers:
        headers.update(extra_headers)
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        conn.request("POST", "/" + path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def test_scoped_gateway_fail_closed_cases(tmp_path):
    """Fail closed everywhere: sidecar down, sidecar timeout, malformed or
    empty metadata, missing/non-bool allow, and empty/missing denyBody each
    return non-2xx and the stub writer receives zero requests."""
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")

    bundle, _ = two_pod_bundle(tmp_path)
    key_path, jwks_path = scope_issuer.keygen(tmp_path / "keys")
    policy = write_policy(tmp_path, auto={"namespaces": ["shop"], "actions": ["restart"]})
    token, record, _ = scope_issuer.issue(
        bundle, scope_issuer.load_policy(policy), key_pem=key_path.read_bytes(),
        issuer=ISS, audience=AUD, subject="fixer",
    )
    assert token and record["decision"] == "issued"

    state = {"mode": "body", "body": b""}

    class BrokenAuthz(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if size:
                self.rfile.read(size)
            if state["mode"] == "timeout":
                time.sleep(2.5)
                return
            payload = state["body"]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

    fake_srv = ThreadingHTTPServer(("127.0.0.1", 0), BrokenAuthz)
    threading.Thread(target=fake_srv.serve_forever, daemon=True).start()
    delete_rpc = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "kubernetes_pods_delete", "arguments": {"namespace": "shop", "name": "checkout-7f9c"}},
    }
    cases = [
        ("malformed metadata", "body", b"{not-json"),
        ("empty metadata", "body", b""),
        ("allow absent", "body", json.dumps({"denyBody": "x"}).encode()),
        ("allow non-bool string", "body", json.dumps({"allow": "true", "denyBody": ""}).encode()),
        ("allow non-bool null", "body", json.dumps({"allow": None, "denyBody": ""}).encode()),
        ("empty denyBody", "body", json.dumps({"allow": False, "denyBody": ""}).encode()),
        ("missing denyBody", "body", json.dumps({"allow": False}).encode()),
        ("non-string denyBody", "body", json.dumps({"allow": False, "denyBody": 123}).encode()),
        ("sidecar timeout", "timeout", b""),
    ]
    try:
        with _gateway_stack(binary, jwks_path, authz_port=fake_srv.server_port, metadata_mode=True) as (url, work):
            for label, mode, body in cases:
                state["mode"] = mode
                state["body"] = body
                status, _ = _raw_post(url, token, delete_rpc)
                assert not (200 <= status < 300), f"{label}: got {status}"
            # Sidecar down: shut down the fake authz server and re-send.
            fake_srv.shutdown()
            fake_srv.server_close()
            fake_srv = None
            status, _ = _raw_post(url, token, delete_rpc)
            assert not (200 <= status < 300), f"sidecar down: got {status}"
            # The GET/DELETE route fails closed on a sidecar outage too.
            get_status = _get_status(url, token)
            assert not (200 <= get_status < 300), f"sidecar down GET: got {get_status}"
            assert not (work / "writes.log").exists(), (work / "writes.log").read_text()
    finally:
        if fake_srv is not None:
            fake_srv.shutdown()
            fake_srv.server_close()


def test_scoped_gateway_client_header_spoofing_ignored(tmp_path):
    """The opt-in x-scope-check-mode header is controlled by the gateway route
    config only: a client-sent copy is ignored on legacy routes (stays 403,
    0 writes) and overwritten/stripped on metadata routes (never reaches
    scope-check as a spoofed value and never reaches the upstream)."""
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")

    bundle, _ = two_pod_bundle(tmp_path)
    key_path, jwks_path = scope_issuer.keygen(tmp_path / "keys")
    policy = write_policy(tmp_path, auto={"namespaces": ["shop"], "actions": ["restart"]})
    token, record, _ = scope_issuer.issue(
        bundle, scope_issuer.load_policy(policy), key_pem=key_path.read_bytes(),
        issuer=ISS, audience=AUD, subject="fixer",
    )
    assert token and record["decision"] == "issued"

    denied_delete = {
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "kubernetes_pods_delete", "arguments": {"namespace": "shop", "name": "other-pod"}},
    }

    # 1. Legacy route config (no x-scope-check-mode / no directResponse):
    # client sends x-scope-check-mode: metadata; gateway must NOT forward it
    # to scope-check, so denied delete stays HTTP 403 and never hits writer.
    checker_legacy = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE))
    with _gateway_stack(binary, jwks_path, checker_legacy, metadata_mode=False) as (url, work):
        status, _ = _raw_post(url, token, denied_delete, extra_headers={"x-scope-check-mode": "metadata"})
        assert status == 403
        assert not (work / "writes.log").exists()

    # 2. Metadata route config: client sends spoofed x-scope-check-mode: off;
    # gateway overwrites it on the extAuthz call (denied delete still returns
    # HTTP 200 JSON-RPC error, 0 writes) and strips it before the upstream.
    checker_meta = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE))
    with _gateway_stack(binary, jwks_path, checker_meta, metadata_mode=True) as (url, work):
        status, raw = _raw_post(url, token, denied_delete, extra_headers={"x-scope-check-mode": "off"})
        assert status == 200
        rpc_resp = json.loads(raw)
        assert rpc_resp["id"] == 7
        assert rpc_resp["error"]["code"] == -32001
        assert "shop/other-pod" in rpc_resp["error"]["message"]
        assert not (work / "writes.log").exists()

        # Allowed read with spoofed header: upstream must not see x-scope-check-mode.
        async def _read_with_spoofed_header():
            headers = {"Authorization": f"Bearer {token}", "x-scope-check-mode": "spoofed"}
            async with Client(StreamableHttpTransport(url, headers=headers), mode="auto") as client:
                res = await client.call_tool(
                    "kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"},
                    raise_on_error=False,
                )
                assert not res.is_error

        asyncio.run(_read_with_spoofed_header())
        assert not (work / "seen_mode_header.log").exists()