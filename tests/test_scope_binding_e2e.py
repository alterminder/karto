"""Certificate-bound scope tokens end-to-end against the pinned agentgateway v1.7.0: downstream mTLS
on the scoped route, the gateway forwards the VERIFIED client identity from
source.tls (x-agent-spiffe-id + x-agent-client-cert), and scope-check
enforces the RFC 8705 cnf binding. Throwaway test PKI (tests/pki_helpers.py);
no SPIRE, no homelab. Skipped unless AGENTGATEWAY_BINARY points at the
pinned v1.7.0 binary, like the other runtime tests.

Proves at runtime what an earlier source inspection found:
source.tls (flattened into the CEL root as source.spiffeId /
source.certificate) carries the downstream caller's identity, and
extAuthz's addRequestHeaders OVERWRITES any client-spoofed identity header
with the verified value (in v1.7.0 extAuthz runs before transformations, so
the overwrite — not the transformation strip — is the checker's protection;
the strip sanitizes what the backend sees).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import http.client
import json
import logging
import os
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

import pki_helpers
from karto import scope_issuer
from karto.scope_check import ScopeChecker, load_rules, make_server

from test_scope_issuer import ISS, AUD, pod_application_bundle, write_policy

ROOT = Path(__file__).resolve().parents[1]
RULES_FILE = ROOT / "examples" / "scoped-gateway" / "scope-rules.yaml"
AGENT_ID = "spiffe://alter.lab/ns/mcgp-demo/sa/kodbot"
OTHER_ID = "spiffe://alter.lab/ns/mcgp-demo/sa/other-agent"
COARSE_RULE = (
    'has(jwt.scope_id) && (mcp.tool.name == "pods_get" '
    '|| mcp.tool.name == "resources_get" || mcp.tool.name == "events_list")'
)
IDENTITY_SET = {
    "x-agent-spiffe-id": "source.spiffeId",
    "x-agent-client-cert": "base64Encode(source.certificate)",
}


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


@contextlib.contextmanager
def _mtls_stack(binary, work, jwks_path, checker, pki):
    """scope-check sidecar + stub writer + agentgateway with an mTLS
    listener; yields the https gateway URL. Mirrors
    examples/scoped-gateway/mtls-policy.yaml (POST metadata route + plain
    protocol route, one shared backend)."""
    checker_server = make_server(checker, "127.0.0.1", 0)
    threading.Thread(target=checker_server.serve_forever, daemon=True).start()
    stub_port, gateway_port = _free_port(), _free_port()
    authz_port = checker_server.server_port
    token_header = {
        "x-scope-token": "jwt.rawToken.unredacted()",
        **IDENTITY_SET,
    }
    strip = {"transformations": {"request": {
        "remove": ["x-agent-spiffe-id", "x-agent-client-cert", "x-scope-check-mode",
                   "x-scope-check-require-binding"],
    }}}
    jwt_policy = {"mode": "strict", "issuer": ISS, "audiences": [AUD],
                  "jwks": {"file": str(jwks_path)}}
    ext_http = {"addRequestHeaders": {**token_header, "x-scope-check-mode": "'metadata'"},
                "metadata": {"allow": "json(response.body).allow",
                             "denyBody": "json(response.body).denyBody"}}
    post_policies = {
        "jwtAuth": jwt_policy,
        "mcpAuthorization": {"rules": [COARSE_RULE]},
        **strip,
        "extAuthz": {"host": f"127.0.0.1:{authz_port}",
                     "protocol": {"http": ext_http},
                     "includeRequestBody": {"maxRequestBytes": 65536},
                     "failureMode": "deny"},
        "directResponse": {"conditional": [
            {"condition": ("has(extauthz.allow) && type(extauthz.allow) == bool "
                           "&& extauthz.allow == false && has(extauthz.denyBody) "
                           "&& type(extauthz.denyBody) == string && extauthz.denyBody != ''"),
             "status": 200, "headers": {"content-type": "'application/json'"},
             "bodyExpression": "extauthz.denyBody"},
            {"condition": "!(has(extauthz.allow) && type(extauthz.allow) == bool && extauthz.allow == true)",
             "status": 403, "body": "forbidden"},
        ]},
    }
    protocol_policies = {
        "jwtAuth": jwt_policy,
        "mcpAuthorization": {"rules": [COARSE_RULE]},
        **strip,
        "extAuthz": {"host": f"127.0.0.1:{authz_port}",
                     "protocol": {"http": {"addRequestHeaders": dict(token_header)}},
                     "includeRequestBody": {"maxRequestBytes": 65536},
                     "failureMode": "deny"},
    }
    # A second pair of routes on /bound/mcp whose extAuthz
    # also sets x-scope-check-require-binding — the same sidecar serves the
    # bearer routes (/mcp) and the bound-only routes (/bound/mcp).
    def _require(policy):
        import copy
        out = copy.deepcopy(policy)
        out["extAuthz"]["protocol"]["http"]["addRequestHeaders"][
            "x-scope-check-require-binding"] = "'true'"
        return out

    backend = {"mcp": {"prefixMode": "always", "failureMode": "failClosed",
                       "targets": [{"name": "kubernetes",
                                    "mcp": {"host": f"http://127.0.0.1:{stub_port}/mcp"}}]}}
    config = {
        "config": {"adminAddr": "off", "statsAddr": "off", "readinessAddr": "off",
                   "session": {"key": secrets.token_hex(32)}},
        "gateways": {"g": {
            "port": gateway_port, "bindAddress": "127.0.0.1",
            "tls": {"cert": str(pki["server_cert"]), "key": str(pki["server_key"]),
                    "root": str(pki["ca"])},
        }},
        "backends": [{"name": "scoped-mcp", **backend}],
        "routes": [
            {"gateways": ["g"], "matches": [{"path": {"pathPrefix": "/bound/mcp"}, "method": "POST"}],
             "policies": _require(post_policies), "backends": [{"backend": "scoped-mcp"}]},
            {"gateways": ["g"], "matches": [{"path": {"pathPrefix": "/bound/mcp"}}],
             "policies": _require(protocol_policies), "backends": [{"backend": "scoped-mcp"}]},
            {"gateways": ["g"], "matches": [{"path": {"pathPrefix": "/mcp"}, "method": "POST"}],
             "policies": post_policies, "backends": [{"backend": "scoped-mcp"}]},
            {"gateways": ["g"], "matches": [{"path": {"pathPrefix": "/mcp"}}],
             "policies": protocol_policies, "backends": [{"backend": "scoped-mcp"}]},
        ],
    }
    (work / "config.yaml").write_text(json.dumps(config))
    procs = []
    try:
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "karto.stubs.scoped_writer",
             "--port", str(stub_port), "--write-log", str(work / "writes.log")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))
        _wait_port(stub_port)
        log = (work / "agw.log").open("w")
        procs.append(subprocess.Popen([binary, "-f", str(work / "config.yaml")],
                                      stdout=log, stderr=subprocess.STDOUT))
        _wait_port(gateway_port)
        yield f"https://localhost:{gateway_port}/mcp"
    finally:
        for proc in procs:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
        checker_server.shutdown()
        checker_server.server_close()


def _client_factory(pki, client="agent"):
    """httpx2 factory presenting the test client certificate over mTLS."""
    import httpx2

    context = ssl.create_default_context(cafile=str(pki["ca"]))
    # The strict X.509 checks Python 3.13+ enables by default, on 3.12 too.
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    if client is not None:
        context.load_cert_chain(str(pki[f"{client}_cert"]), str(pki[f"{client}_key"]))

    def factory(**kwargs):
        kwargs["verify"] = context
        return httpx2.AsyncClient(**kwargs)

    return factory


async def _call(url, token, pki, client="agent", extra_headers=None,
                tool="kubernetes_pods_get",
                arguments={"namespace": "shop", "name": "checkout-7f9c"}):
    """One MCP tool call over mTLS; returns (verdict, detail). A refusal is
    either a JSON-RPC error result (detail = its text, e.g. the checker's
    denyBody) or a transport exception (detail = the exception). Nothing is
    swallowed into a bare REFUSED, so tests can assert WHY it refused."""
    headers = {"Authorization": f"Bearer {token}"}
    headers.update(extra_headers or {})
    try:
        transport = StreamableHttpTransport(url, headers=headers,
                                            httpx_client_factory=_client_factory(pki, client))
        async with Client(transport) as session:
            result = await session.call_tool(tool, arguments, raise_on_error=False)
            if result.is_error:
                text = " ".join(getattr(c, "text", "") for c in result.content)
                return "REFUSED", text
            return "ALLOWED", ""
    except Exception as error:
        return "REFUSED", error


def _tls_context(pki, client="agent"):
    context = ssl.create_default_context(cafile=str(pki["ca"]))
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    if client is not None:
        context.load_cert_chain(str(pki[f"{client}_cert"]), str(pki[f"{client}_key"]))
    return context


def _protocol_request(url, token, pki, method, client="agent", session_id=None,
                      extra_headers=None):
    """One raw GET/DELETE over mTLS; (status, None) or (None, exception)
    when the TLS handshake or connection fails."""
    hostport, path = url.split("://", 1)[1].split("/", 1)
    host, port = hostport.split(":")
    conn = http.client.HTTPSConnection(host, int(port), timeout=10,
                                       context=_tls_context(pki, client))
    headers = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}
    headers.update(extra_headers or {})
    if session_id:
        headers["mcp-session-id"] = session_id
    try:
        conn.request(method, "/" + path, headers=headers)
        resp = conn.getresponse()
        return resp.status, None
    except (ssl.SSLError, OSError) as error:
        return None, error
    finally:
        conn.close()


def _initialize_raw(url, token, pki, client="agent"):
    """Raw initialize + notifications/initialized over mTLS; returns the
    gateway's mcp-session-id for the GET/DELETE probes."""
    hostport, path = url.split("://", 1)[1].split("/", 1)
    host, port = hostport.split(":")
    headers = {"Authorization": f"Bearer {token}",
               "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    conn = http.client.HTTPSConnection(host, int(port), timeout=10,
                                       context=_tls_context(pki, client))
    try:
        init = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                           "clientInfo": {"name": "binding-probe", "version": "0"}}}
        conn.request("POST", "/" + path, body=json.dumps(init).encode(), headers=headers)
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 200, f"probe initialize answered {resp.status}"
        session_id = resp.getheader("mcp-session-id")
        assert session_id
        conn.request("POST", "/" + path,
                     body=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
                     headers={**headers, "mcp-session-id": session_id})
        resp = conn.getresponse()
        resp.read()
        assert resp.status in (200, 202)
        return session_id
    finally:
        conn.close()


class _DecisionCapture(logging.Handler):
    """The checker's own decision lines: the authoritative refusal reason
    (the MCP client may surface a binding refusal as a generic transport
    error when the session-open POST itself is denied)."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def since(self, mark):
        return self.lines[mark:]


def test_mtls_scope_binding_end_to_end(tmp_path):
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")
    version = json.loads(subprocess.check_output([binary, "--version"], text=True))
    assert version["version"] == "1.7.0", version

    work = Path(tempfile.mkdtemp(prefix="karto-binding-e2e-"))
    ca_key, ca_cert = pki_helpers.make_ca(work)
    server_cert, server_key = pki_helpers.make_server_cert(work, ca_key, ca_cert)
    agent_cert, agent_key = pki_helpers.make_client_cert(work, ca_key, ca_cert, AGENT_ID)
    other_cert, other_key = pki_helpers.make_client_cert(work, ca_key, ca_cert, OTHER_ID, stem="other")
    pki = {"ca": work / "ca.pem", "server_cert": server_cert, "server_key": server_key,
           "agent_cert": agent_cert, "agent_key": agent_key,
           "other_cert": other_cert, "other_key": other_key}

    bundle, _ = pod_application_bundle(tmp_path)
    key_path, jwks_path = scope_issuer.keygen(tmp_path / "keys")
    policy = scope_issuer.load_policy(write_policy(tmp_path))
    bound, record, claims = scope_issuer.issue(
        bundle, policy, key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD,
        subject="fixer", agent_id=AGENT_ID, agent_cert=agent_cert.read_bytes(),
    )
    assert bound and record["decision"] == "issued"
    unbound, _, _ = scope_issuer.issue(
        bundle, policy, key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD,
        subject="fixer",
    )
    assert unbound

    checker = ScopeChecker(jwks_path, ISS, AUD, load_rules(RULES_FILE))
    capture = _DecisionCapture()
    checker_log = logging.getLogger("karto.scope-check")
    previous_level = checker_log.level
    checker_log.setLevel(logging.DEBUG)
    checker_log.addHandler(capture)
    try:
        _run_mtls_cases(binary, work, jwks_path, checker, pki, tmp_path, bound, unbound,
                        agent_cert, other_cert, capture)
    finally:
        checker_log.removeHandler(capture)
        checker_log.setLevel(previous_level)


def _run_mtls_cases(binary, work, jwks_path, checker, pki, tmp_path, bound, unbound,
                    agent_cert, other_cert, capture):
    with _mtls_stack(binary, work, jwks_path, checker, pki) as url:
        agw_tail = lambda: (work / "agw.log").read_text()[-1200:]
        # 1. Bound token + the bound agent's own certificate: allowed.
        got, detail = asyncio.run(_call(url, bound, pki))
        assert got == "ALLOWED", (detail, agw_tail())
        # 2. The same stolen token presented with ANOTHER valid CA-issued
        #    client certificate: the gateway forwards that identity and the
        #    checker refuses the cnf mismatch — assert the checker's own
        #    decision reason, not just any failure.
        mark = len(capture.lines)
        got, detail = asyncio.run(_call(url, bound, pki, client="other"))
        assert got == "REFUSED", (detail, agw_tail())
        assert any("deny" in line and "cnf thumbprint" in line
                   for line in capture.since(mark)), capture.since(mark)
        # 3. Spoofed identity headers from the other client: extAuthz
        #    computes the identity headers from source.tls on the separate
        #    authorization request, OVERWRITING the client copies, so the
        #    checker still sees the other identity and refuses.
        spoof_agent = {
            "x-agent-spiffe-id": AGENT_ID,
            "x-agent-client-cert": base64.b64encode(agent_cert.read_bytes()).decode(),
        }
        mark = len(capture.lines)
        got, detail = asyncio.run(_call(url, bound, pki, client="other",
                                        extra_headers=spoof_agent))
        assert got == "REFUSED", (detail, agw_tail())
        assert any("deny" in line and "cnf thumbprint" in line
                   for line in capture.since(mark)), capture.since(mark)
        # 3b. Positive control: the RIGHT client with spoofed OTHER_ID
        #     headers is still ALLOWED — the gateway replaces the copies
        #     with the verified identity, so spoofing changes nothing in
        #     either direction.
        spoof_other = {
            "x-agent-spiffe-id": OTHER_ID,
            "x-agent-client-cert": base64.b64encode(other_cert.read_bytes()).decode(),
        }
        got, detail = asyncio.run(_call(url, bound, pki, client="agent",
                                        extra_headers=spoof_other))
        assert got == "ALLOWED", (detail, agw_tail())
        # 4. Unbound token behaves as today: any CA-issued client passes.
        for client in ("agent", "other"):
            got, detail = asyncio.run(_call(url, unbound, pki, client=client))
            assert got == "ALLOWED", (client, detail, agw_tail())
        # 5. No client certificate at all: the mTLS listener refuses the
        #    TLS handshake (fail closed before any policy runs). The MCP
        #    client wraps the failure in a generic connect RuntimeError, so
        #    assert connect failure here and the exact TLS error on the raw
        #    probe in step 7; the checker must have seen nothing.
        mark = len(capture.lines)
        got, detail = asyncio.run(_call(url, bound, pki, client=None))
        assert got == "REFUSED" and isinstance(detail, Exception), (detail, agw_tail())
        assert "failed to connect" in str(detail).lower(), detail
        assert capture.since(mark) == [], capture.since(mark)
        # 6. Protocol verbs: a full session (initialize POST, GET SSE stream,
        #    DELETE) on the bound token with the right cert completes.
        async def _full_session():
            transport = StreamableHttpTransport(
                url, headers={"Authorization": f"Bearer {bound}"},
                httpx_client_factory=_client_factory(pki))
            async with Client(transport, mode="legacy") as session:
                result = await session.call_tool(
                    "kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"},
                    raise_on_error=False)
                assert not result.is_error
        asyncio.run(_full_session())
        # 6b. Wrong-cert GET and DELETE on a session opened with the right
        #     cert: the protocol route forwards the verified identity, and
        #     the checker denies both verbs for the bound token. Spoofed
        #     agent-identity headers on the same wrong-cert requests change
        #     nothing: addRequestHeaders overwrites them too.
        session_id = _initialize_raw(url, bound, pki)
        for method in ("GET", "DELETE"):
            status, error = _protocol_request(url, bound, pki, method,
                                              client="other", session_id=session_id)
            assert status == 403, (method, status, error, agw_tail())
            status, error = _protocol_request(
                url, bound, pki, method, client="other", session_id=session_id,
                extra_headers=spoof_agent)
            assert status == 403, (method, "spoofed", status, error, agw_tail())
        #     With the right cert the GET stream opens (200).
        status, error = _protocol_request(url, bound, pki, "GET",
                                          client="agent", session_id=session_id)
        assert status == 200, (status, error, agw_tail())
        # 7. A raw GET without a client cert never completes the handshake:
        #    a TLS-layer error, never an HTTP status.
        status, error = _protocol_request(url, bound, pki, "GET", client=None)
        assert status is None and isinstance(error, (ssl.SSLError, OSError)), (status, error)
        # 8. Out-of-scope arguments stay refused with the right identity
        #    (the binding does not widen the scope).
        mark = len(capture.lines)
        got, detail = asyncio.run(_call(url, bound, pki, arguments={
            "namespace": "shop", "name": "other-pod"}))
        assert got == "REFUSED", (detail, agw_tail())
        assert any("deny" in line and "not in scope" in line
                   for line in capture.since(mark)), capture.since(mark)
        # 9. The bound-only routes (/bound/mcp) send
        #    x-scope-check-require-binding: an unbound token with a VALID
        #    client cert is refused there (the checker's own deny reason),
        #    while the same token on /mcp still works (step 4 above).
        bound_url = url.replace("/mcp", "/bound/mcp")
        mark = len(capture.lines)
        got, detail = asyncio.run(_call(bound_url, unbound, pki))
        assert got == "REFUSED", (detail, agw_tail())
        assert any("deny" in line and "requires a certificate-bound token" in line
                   for line in capture.since(mark)), capture.since(mark)
        #    The bound token with its own cert passes the bound-only route.
        got, detail = asyncio.run(_call(bound_url, bound, pki))
        assert got == "ALLOWED", (detail, agw_tail())
        #    The same bound token with ANOTHER valid fixer-CA cert is
        #    refused there too: requiring binding never waives the
        #    cnf-thumbprint check (PR #104 review P2).
        mark = len(capture.lines)
        got, detail = asyncio.run(_call(bound_url, bound, pki, client="other"))
        assert got == "REFUSED", (detail, agw_tail())
        assert any("deny" in line and "cnf thumbprint" in line
                   for line in capture.since(mark)), capture.since(mark)
        #    Protocol verbs included: an unbound GET on the bound-only
        #    route is refused (session opened there with the bound token).
        session_id = _initialize_raw(bound_url, bound, pki)
        status, error = _protocol_request(bound_url, unbound, pki, "GET",
                                          session_id=session_id)
        assert status == 403, (status, error, agw_tail())
        #    A client-sent copy of the header on the bearer routes never
        #    reaches the checker: v1.7.0 HTTP extAuthz forwards only
        #    Authorization plus includeRequestHeaders/addRequestHeaders
        #    (config reference: "If unset, ... HTTP sends only
        #    Authorization"), so it cannot even make those requests
        #    stricter — harmless in the strongest sense.
        got, detail = asyncio.run(_call(url, unbound, pki, extra_headers={
            "x-scope-check-require-binding": "true"}))
        assert got == "ALLOWED", (detail, agw_tail())
        # No writes ever reached the stub writer.
        assert not (work / "writes.log").exists()
