"""Runtime check of agentgateway v1.7.0 backendAuth.oauthTokenExchange (RFC 8693).

Runs the pinned gateway with jwtAuth -> extAuthz -> mcpAuthorization ->
backendAuth (the observed v1.7.0 order) against a stub /token issuer and a
stub GitHub MCP upstream, and checks: the CEL expression subject source takes
the scope JWT after jwtAuth strips Authorization; privateKeyJwt client auth
(RFC 7523) verifies at the issuer with a fresh assertion per exchange; the
exchange cache (hit, per-subject / extra-param / actor keying, expires_in
renewal, the exact 15 s safety margin, the subject-exp cap, defaultTtl
fallback, omitted-cache defaults, maxEntries: 0 per-request exchange); each
guard's ordering in isolation (the mcpAuthorization denial is measured with
the cache disabled and reports as "unknown resource"); the exchanged token
lands in Authorization on EVERY upstream HTTP request while the scope JWT
never does; a header-sourced actorToken is forwarded, stripped, and required.
A recording proxy in front of the upstream logs every HTTP request, so
containment is measured at the HTTP boundary.
Exit code 0 means every check passed.

Usage: python token_exchange_spike.py --binary <agentgateway 1.7.0> [--report out.json]
"""
from __future__ import annotations

import argparse, asyncio, base64, contextlib, http.client, json, os, secrets, shutil, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

VERSION = "1.7.0"
ISS, AUD = "karto-scope-issuer", "agentgateway"
CLIENT_ID = "agentgateway-fixer"
GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
JWT_TYPE = "urn:ietf:params:oauth:token-type:jwt"
ACCESS_TYPE = "urn:ietf:params:oauth:token-type:access_token"
RULE = 'has(jwt.scope_id) && mcp.tool.name == "get_file_contents"'
SAFE_METHODS = {"initialize", "ping", "tools/list", "server/discover"}
ARGS = {"owner": "demo", "repo": "shop", "path": "README.md"}

UPSTREAM = '''
import sys
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
mcp = FastMCP("stub-github")
@mcp.tool
def get_file_contents(owner: str, repo: str, path: str) -> dict:
    headers = {k.lower(): v for k, v in get_http_headers(include_all=True).items()}
    return {"authorization": headers.get("authorization", ""), "repo": owner + "/" + repo, "path": path}
@mcp.tool
def delete_file(owner: str, repo: str, path: str) -> dict:
    headers = {k.lower(): v for k, v in get_http_headers(include_all=True).items()}
    return {"authorization": headers.get("authorization", ""), "deleted": path}
mcp.run(transport="http", host="127.0.0.1", port=int(sys.argv[1]), show_banner=False)
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port: int, seconds: float = 20) -> None:
    end = time.time() + seconds
    while time.time() < end:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise RuntimeError(f"port {port} never opened")


def b64(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()


def upstream_proxy(stub_port: int, proxy_port: int, log_path: Path) -> ThreadingHTTPServer:
    """Recording reverse proxy: log EVERY HTTP request (headers and body)
    before forwarding it to the MCP stub, and stream the answer back. This is
    the HTTP boundary where credential containment is measured — protocol
    traffic included, not just executed tools."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def proxy(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            record = {"method": self.command, "path": self.path,
                      "headers": {k.lower(): v for k, v in self.headers.items()},
                      "body": body.decode("utf-8", "replace")}
            with log_path.open("a") as f:
                f.write(json.dumps(record) + "\n")
            conn = http.client.HTTPConnection("127.0.0.1", stub_port, timeout=60)
            try:
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in ("host", "connection", "content-length", "transfer-encoding")}
                conn.request(self.command, self.path, body=body, headers=headers)
                resp = conn.getresponse()
                self.send_response(resp.status)
                for k, v in resp.getheaders():
                    if k.lower() not in ("content-length", "transfer-encoding", "connection"):
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    self.wfile.write(line)
                    self.wfile.flush()
            except OSError:
                pass  # the client hung up (e.g. closed its SSE stream)
            finally:
                conn.close()

        do_POST = do_GET = do_DELETE = proxy

    srv = ThreadingHTTPServer(("127.0.0.1", proxy_port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def stub_issuer(scope_pub, gateway_pub, state: dict) -> ThreadingHTTPServer:
    """RFC 8693 /token: authenticate the gateway with its RFC 7523 client
    assertion, verify the scope JWT, answer a unique opaque installation
    token per exchange. state controls expires_in / omission / rejection."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            form = dict(urllib.parse.parse_qsl(body))
            rec = {"received_at": time.time(),
                   "form": {k: v for k, v in form.items() if k not in ("subject_token", "client_assertion")},
                   "subject_token": form.get("subject_token"), "actor_token": form.get("actor_token")}

            def fail(error, desc):
                state["failures"].append({"error": error, "desc": desc})
                payload = json.dumps({"error": error, "error_description": desc}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            if self.path != "/token" or state["mode"] == "reject":
                return fail("invalid_client", "spike rejection")
            try:
                assert form.get("grant_type") == GRANT, "grant_type"
                assert form.get("client_assertion_type") == ASSERTION_TYPE, "client_assertion_type"
                assertion = jwt.decode(
                    form["client_assertion"], gateway_pub, algorithms=["RS256"],
                    audience=state["assertion_audience"], issuer=CLIENT_ID, leeway=10,
                    options={"require": ["exp", "iss", "sub", "aud", "jti"]},
                )
                assert assertion["sub"] == CLIENT_ID, "assertion sub"
                rec["assertion_claims"] = assertion
                rec["assertion_header"] = jwt.get_unverified_header(form["client_assertion"])
                assert form.get("subject_token_type") == JWT_TYPE, "subject_token_type"
                subject = jwt.decode(
                    form["subject_token"], scope_pub, algorithms=["RS256"],
                    audience=AUD, issuer=ISS, leeway=0,
                    options={"require": ["exp", "iss", "aud", "jti"]},
                )
                rec["subject_jti"] = subject["jti"]
            except Exception as e:
                return fail("invalid_request", f"{type(e).__name__}: {e}")
            token = f"stub-installation-token-{len(state['exchanges']) + 1}"
            rec["access_token"] = token
            state["exchanges"].append(rec)
            resp = {"access_token": token, "issued_token_type": ACCESS_TYPE, "token_type": "Bearer"}
            if not state["omit_expires_in"]:
                resp["expires_in"] = state["expires_in"]
            payload = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def scope_checker(scope_pub, decisions: list) -> ThreadingHTTPServer:
    """extAuthz sidecar: re-verify the forwarded scope JWT, allow protocol
    traffic and get_file_contents on the scope's repository only. Every
    decision records the token jti and tool so ordering checks can attribute
    traffic to one exact RPC."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def decide(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            raw = self.headers.get("x-scope-token", "")
            verdict, why, jti, tool = 403, "no token", None, None
            if raw:
                try:
                    claims = jwt.decode(raw, scope_pub, algorithms=["RS256"], audience=AUD, issuer=ISS, leeway=0)
                    jti = claims.get("jti")
                    if self.command in ("GET", "DELETE"):
                        verdict, why = (403, "body on protocol verb") if body else (200, "protocol")
                    else:
                        rpc = json.loads(body) if body else None
                        if not isinstance(rpc, dict):
                            why = "not one JSON-RPC object"
                        elif rpc.get("method") in SAFE_METHODS or str(rpc.get("method", "")).startswith("notifications/"):
                            verdict, why = 200, "safe method"
                        elif rpc.get("method") != "tools/call":
                            why = "method not allowed"
                        else:
                            p = rpc.get("params") or {}
                            args = p.get("arguments") or {}
                            tool = p.get("name")
                            # Both tools are in scope here: the extAuthz check
                            # isolates argument scoping, while mcpAuthorization
                            # alone must refuse delete_file (tool-name rule).
                            if tool in ("github_get_file_contents", "github_delete_file") \
                                    and f"{args.get('owner')}/{args.get('repo')}" == claims.get("repo"):
                                verdict, why = 200, "in scope"
                            else:
                                why = "out of scope"
                except Exception as e:
                    why = type(e).__name__
            decisions.append({"verdict": verdict, "why": why, "jti": jti, "tool": tool, "time": time.time()})
            self.send_response(verdict)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET = do_DELETE = decide

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def gateway_config(work, issuer_port, checker_port, jwks_path, *, cache, actor, placement="route", extra_params=False):
    exchange = {
        "host": f"127.0.0.1:{issuer_port}",
        "path": "/token",
        "clientAuth": {
            "method": "privateKeyJwt", "clientId": CLIENT_ID,
            "signingKey": {"file": str(work / "gateway-key.pem")},
            "alg": "RS256", "kid": "gw-1",
            "assertionAudience": f"http://127.0.0.1:{issuer_port}/token",
        },
        "subjectToken": {"tokenType": JWT_TYPE, "source": {"expression": "jwt.rawToken.unredacted()"}},
    }
    if cache is not None:
        exchange["cache"] = cache
    if actor:
        exchange["actorToken"] = {"source": {"header": {"name": "x-actor-token", "prefix": "Bearer "}}}
    if extra_params:
        exchange["additionalParams"] = {"spike_variant": 'request.headers["x-spike-variant"]'}
    policies = {
        "jwtAuth": {"mode": "strict", "issuer": ISS, "audiences": [AUD], "jwks": {"file": str(jwks_path)}},
        "mcpAuthorization": {"rules": [RULE]},
        "extAuthz": {"host": f"127.0.0.1:{checker_port}",
                     "protocol": {"http": {"addRequestHeaders": {"x-scope-token": "jwt.rawToken.unredacted()"}}},
                     "includeRequestBody": {"maxRequestBytes": 65536}, "failureMode": "deny"},
    }
    backend = {"mcp": {"prefixMode": "always", "failureMode": "failClosed",
                       "targets": [{"name": "github", "mcp": {"host": "http://127.0.0.1:0/mcp"}}]}}
    cfg = {
        # A fixed session key: without one, v1.7.0 generates a key and
        # rewrites this file, and the delayed reload replaces the exchange
        # cache mid-test.
        "config": {"adminAddr": "off", "statsAddr": "off", "readinessAddr": "off",
                   "session": {"key": secrets.token_hex(32)}},
        "gateways": {"g": {"port": 0, "bindAddress": "127.0.0.1"}},
    }
    if placement == "route":
        policies["backendAuth"] = {"oauthTokenExchange": exchange}
        cfg["routes"] = [{"gateways": ["g"], "policies": policies, "backends": [backend]}]
    else:
        cfg["backends"] = [{"name": "github-mcp", **backend,
                            "policies": {"backendAuth": {"oauthTokenExchange": exchange}}}]
        cfg["routes"] = [{"gateways": ["g"], "policies": policies, "backends": [{"backend": "github-mcp"}]}]
    return cfg


@contextlib.contextmanager
def stack(binary, work, cfg, upstream_log):
    stub_port, proxy_port, gateway_port = free_port(), free_port(), free_port()
    cfg["gateways"]["g"]["port"] = gateway_port
    targets = (cfg["routes"][0]["backends"][0].get("mcp")
               or next(b for b in cfg["backends"] if b["name"] == "github-mcp")["mcp"])["targets"]
    targets[0]["mcp"]["host"] = f"http://127.0.0.1:{proxy_port}/mcp"
    (work / "stub.py").write_text(UPSTREAM)
    (work / "config.yaml").write_text(json.dumps(cfg))
    procs = []
    proxy = upstream_proxy(stub_port, proxy_port, upstream_log)
    try:
        procs.append(subprocess.Popen([sys.executable, str(work / "stub.py"), str(stub_port)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        wait_port(stub_port)
        log = (work / "agw.log").open("a")
        procs.append(subprocess.Popen([binary, "-f", str(work / "config.yaml")], stdout=log, stderr=subprocess.STDOUT))
        wait_port(gateway_port)
        yield f"http://127.0.0.1:{gateway_port}/mcp"
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        proxy.shutdown()
        proxy.server_close()


async def call(url, token, tool="github_get_file_contents", args=None, extra_headers=None):
    headers = {"x-spike-variant": "v1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    try:
        async with Client(StreamableHttpTransport(url, headers=headers)) as c:
            r = await c.call_tool(tool, args or ARGS, raise_on_error=False)
            if r.is_error:
                return "REFUSED", None
            data = getattr(r, "data", None)
            if data is None and r.content:
                data = json.loads(r.content[0].text)
            return "ALLOWED", data
    except Exception:
        return "REFUSED", None


def rpc_call(url, token, tool, args, session=None):
    """One raw tools/call POST with no MCP handshake, so traffic deltas
    around it measure only that RPC. Returns (verdict, payload)."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": args}}).encode()
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream", "x-spike-variant": "v1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if session:
        headers["mcp-session-id"] = session
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = resp.read().decode()
    except urllib.error.HTTPError as e:
        return "REFUSED", e.read().decode()
    return ("REFUSED" if '"error"' in payload else "ALLOWED"), payload


def mcp_handshake(url, token):
    """initialize + notifications/initialized over raw HTTP; returns the
    gateway session id. In stateful mode (the default) the MCP transport
    requires a session for tools/call, so the mcpAuthorization case must
    establish one before the denied RPC."""
    def post(payload, session=None):
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "Authorization": f"Bearer {token}", "x-spike-variant": "v1"}
        if session:
            headers["mcp-session-id"] = session
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
            return resp.headers.get("mcp-session-id")

    sid = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "spike", "version": "0"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    return sid


def read_log(path: Path) -> list:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def renew_observed(url, token, first_auth, seconds, **kwargs):
    """Bounded observation of cache expiry: keep calling until the upstream
    credential changes (a real re-exchange), never a fixed sleep."""
    start = time.monotonic()
    end = start + seconds
    while time.monotonic() < end:
        got, data = asyncio.run(call(url, token, **kwargs))
        if got == "ALLOWED" and data and data["authorization"] != first_auth:
            return time.monotonic() - start
        time.sleep(0.2)
    return None


def run(binary: str, work: Path) -> dict:
    version = json.loads(subprocess.check_output([binary, "--version"], text=True))
    if version["version"] != VERSION:
        raise RuntimeError(f"expected agentgateway {VERSION}, got {version['version']}")
    scope_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    gateway_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = scope_key.public_key().public_numbers()
    jwks_path = work / "jwks.json"
    jwks_path.write_text(json.dumps({"keys": [{"kty": "RSA", "kid": "scope", "use": "sig", "alg": "RS256", "n": b64(pub.n), "e": b64(pub.e)}]}))
    (work / "gateway-key.pem").write_bytes(gateway_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    gateway_pub = gateway_key.public_key()

    now = int(time.time())

    def token(jti, exp=None, **extra):
        claims = {"iss": ISS, "aud": AUD, "sub": "fixer", "iat": now, "exp": exp or now + 900,
                  "jti": jti, "scope_id": "scope-1", "repo": "demo/shop", **extra}
        return jwt.encode(claims, scope_key, algorithm="RS256", headers={"kid": "scope"})

    tok_a, tok_b = token("jti-a"), token("jti-b")
    tok_mcp, tok_ext = token("jti-mcp"), token("jti-ext")
    tok_reject, tok_ttl, tok_short = token("jti-reject"), token("jti-ttl"), token("jti-short")
    tok_default, tok_actor = token("jti-default"), token("jti-actor")
    tok_disabled, tok_backend = token("jti-disabled"), token("jti-backend")
    tok_expired = token("jti-expired", exp=now - 600)
    actor1 = jwt.encode({"iss": CLIENT_ID, "sub": CLIENT_ID, "aud": "fixer-issuer", "iat": now, "exp": now + 300, "jti": "actor-1"},
                        gateway_key, algorithm="RS256", headers={"kid": "gw-1"})
    actor2 = jwt.encode({"iss": CLIENT_ID, "sub": CLIENT_ID, "aud": "fixer-issuer", "iat": now, "exp": now + 300, "jti": "actor-2"},
                        gateway_key, algorithm="RS256", headers={"kid": "gw-1"})
    all_secrets = [tok_a, tok_b, tok_mcp, tok_ext, tok_reject, tok_ttl, tok_short, tok_default,
                   tok_actor, tok_disabled, tok_backend, tok_expired, actor1, actor2]

    evidence = {}
    decisions: list = []
    checker = scope_checker(scope_key.public_key(), decisions)

    def new_issuer():
        state = {"mode": "ok", "expires_in": 3600, "omit_expires_in": False,
                 "exchanges": [], "failures": [], "assertion_audience": ""}
        srv = stub_issuer(scope_key.public_key(), gateway_pub, state)
        state["assertion_audience"] = f"http://127.0.0.1:{srv.server_port}/token"
        return srv, state

    try:
        # Stack 1: route-level backendAuth, cache with a 30 s defaultTtl,
        # an extra form parameter keyed off a request header.
        issuer, state = new_issuer()
        cfg = gateway_config(work, issuer.server_port, checker.server_port, jwks_path,
                             cache={"maxEntries": 8192, "defaultTtl": "30s"}, actor=False, extra_params=True)
        evidence["config"] = cfg
        log1 = work / "upstream1.jsonl"
        with stack(binary, work, cfg, log1) as url:
            got, data = asyncio.run(call(url, tok_a))
            evidence["first_call"] = {"got": got, "data": data}
            n_after_first = len(state["exchanges"])
            got2, data2 = asyncio.run(call(url, tok_a))
            evidence["cache_hit"] = {"got": got2, "data": data2, "exchanges": len(state["exchanges"])}
            got3, data3 = asyncio.run(call(url, tok_b))
            evidence["distinct_subject"] = {"got": got3, "data": data3, "exchanges": len(state["exchanges"])}
            gotv, datav = asyncio.run(call(url, tok_a, extra_headers={"x-spike-variant": "v2"}))
            evidence["extra_param_key"] = {"got": gotv, "data": datav, "exchanges": len(state["exchanges"])}

            # Ordering, one guard at a time, each with a fresh uncached
            # subject and a single tools/call POST, so the deltas measure only
            # the denied RPC. The mcpAuthorization denial is measured in the
            # cache-disabled stack below, where no cache lookup can mask it.
            ordering = {}
            for label, tok, tool, args in [
                ("no_token", None, "github_get_file_contents", ARGS),
                ("expired", tok_expired, "github_get_file_contents", ARGS),
                ("ext_authz", tok_ext, "github_get_file_contents", {**ARGS, "repo": "other"}),
            ]:
                before = (len(state["exchanges"]), len(decisions), len(read_log(log1)))
                gotx, payload = rpc_call(url, tok, tool, args)
                after = (len(state["exchanges"]), len(decisions), len(read_log(log1)))
                ordering[label] = {"got": gotx, "payload": payload[:200],
                                   "delta_exchanges": after[0] - before[0],
                                   "delta_checker": after[1] - before[1],
                                   "delta_upstream": after[2] - before[2]}
            evidence["ordering"] = ordering

            upstream_before = len(read_log(log1))
            state["mode"] = "reject"
            got_reject, _ = asyncio.run(call(url, tok_reject))
            evidence["exchange_failure"] = {"got": got_reject, "failures": len(state["failures"]),
                                            "upstream_before": upstream_before,
                                            "upstream_after": len(read_log(log1))}
            state.update(mode="ok", expires_in=30)  # cached ~15 s: expires_in minus the safety margin
            _, data_t1 = asyncio.run(call(url, tok_ttl))
            _, data_t2 = asyncio.run(call(url, tok_ttl))
            elapsed = renew_observed(url, tok_ttl, (data_t1 or {}).get("authorization"), 25)
            evidence["expires_in"] = {"first": data_t1, "second": data_t2, "renew_after_s": elapsed}
            state["expires_in"] = 15  # exactly the safety margin: never cached
            _, data_s1 = asyncio.run(call(url, tok_short))
            _, data_s2 = asyncio.run(call(url, tok_short))
            evidence["safety_margin"] = {"first": data_s1, "second": data_s2}
            state["expires_in"] = 3600
            tok_cap = token("jti-cap", exp=int(time.time()) + 20)  # cache life ~5 s despite expires_in 3600
            all_secrets.append(tok_cap)
            _, data_c1 = asyncio.run(call(url, tok_cap))
            _, data_c2 = asyncio.run(call(url, tok_cap))
            elapsed_cap = renew_observed(url, tok_cap, (data_c1 or {}).get("authorization"), 15)
            evidence["subject_exp_cap"] = {"first": data_c1, "second": data_c2, "renew_after_s": elapsed_cap}
            state["omit_expires_in"] = True  # falls back to the configured 30 s defaultTtl
            _, data_d1 = asyncio.run(call(url, tok_default))
            _, data_d2 = asyncio.run(call(url, tok_default))
            elapsed_default = renew_observed(url, tok_default, (data_d1 or {}).get("authorization"), 25)
            evidence["default_ttl"] = {"first": data_d1, "second": data_d2, "renew_after_s": elapsed_default}
        exchanges1 = list(state["exchanges"])
        issuer.shutdown(); issuer.server_close()
        upstream1 = read_log(log1)

        # Stack 2: cache enabled WITH actorToken — actor keying, forwarding,
        # stripping, and the missing-header refusal.
        issuer2, state2 = new_issuer()
        cfg2 = gateway_config(work, issuer2.server_port, checker.server_port, jwks_path,
                              cache={"maxEntries": 8192, "defaultTtl": "30s"}, actor=True)
        log2 = work / "upstream2.jsonl"
        with stack(binary, work, cfg2, log2) as url:
            hdr = {"x-actor-token": f"Bearer {actor1}"}
            got_a1, data_a1 = asyncio.run(call(url, tok_actor, extra_headers=hdr))
            got_a2, data_a2 = asyncio.run(call(url, tok_actor, extra_headers=hdr))
            got_a3, data_a3 = asyncio.run(call(url, tok_actor, extra_headers={"x-actor-token": f"Bearer {actor2}"}))
            before = (len(state2["exchanges"]), len(read_log(log2)))
            got_missing, _ = asyncio.run(call(url, tok_actor))
            after = (len(state2["exchanges"]), len(read_log(log2)))
            evidence["actor"] = {"got": [got_a1, got_a2, got_a3], "first": data_a1, "second": data_a2, "third": data_a3,
                                 "exchanges": len(state2["exchanges"]),
                                 "actor_tokens": [e["actor_token"] for e in state2["exchanges"]],
                                 "actor_types": [e["form"].get("actor_token_type") for e in state2["exchanges"]],
                                 "missing": {"got": got_missing, "delta_exchanges": after[0] - before[0],
                                             "delta_upstream": after[1] - before[1]}}
        issuer2.shutdown(); issuer2.server_close()
        upstream2 = read_log(log2)

        # Stack 3: cache disabled — every upstream HTTP request must exchange.
        issuer3, state3 = new_issuer()
        cfg3 = gateway_config(work, issuer3.server_port, checker.server_port, jwks_path,
                              cache={"maxEntries": 0}, actor=False)
        log3 = work / "upstream3.jsonl"
        with stack(binary, work, cfg3, log3) as url:
            got_d1, data_d1 = asyncio.run(call(url, tok_disabled))
            got_d2, data_d2 = asyncio.run(call(url, tok_disabled))
            evidence["cache_disabled"] = {"got": [got_d1, got_d2], "first": data_d1, "second": data_d2,
                                          "exchanges": len(state3["exchanges"]),
                                          "upstream_requests": len(read_log(log3))}

            # mcpAuthorization ordering, measured with the cache DISABLED:
            # every backendAuth run must exchange, so zero new exchanges on
            # the denied RPC proves backendAuth was skipped — a warm cache
            # key cannot mask the order. The handshake exchanges first
            # (precondition asserted); snapshots follow it, so the deltas
            # cover only the denied RPC. v1.7.0 reports the denial as 400
            # "unknown resource" (anti-enumeration).
            n_before_handshake = len(state3["exchanges"])
            sid = mcp_handshake(url, tok_mcp)
            handshake_exchanges = len(state3["exchanges"]) - n_before_handshake
            before = (len(state3["exchanges"]), len(decisions), len(read_log(log3)))
            gotx, payload = rpc_call(url, tok_mcp, "github_delete_file", ARGS, session=sid)
            after = (len(state3["exchanges"]), len(decisions), len(read_log(log3)))
            evidence["ordering_mcp_disabled"] = {
                "got": gotx, "payload": payload[:200], "handshake_exchanges": handshake_exchanges,
                "delta_exchanges": after[0] - before[0],
                "delta_checker": after[1] - before[1],
                "delta_upstream": after[2] - before[2]}
        issuer3.shutdown(); issuer3.server_close()
        upstream3 = read_log(log3)

        # Stack 4: backend-level backendAuth and an OMITTED cache (defaults).
        issuer4, state4 = new_issuer()
        cfg4 = gateway_config(work, issuer4.server_port, checker.server_port, jwks_path,
                              cache=None, actor=False, placement="backend")
        log4 = work / "upstream4.jsonl"
        with stack(binary, work, cfg4, log4) as url:
            got_b1, data_b1 = asyncio.run(call(url, tok_backend))
            got_b2, data_b2 = asyncio.run(call(url, tok_backend))
            evidence["backend_level"] = {"got": [got_b1, got_b2], "first": data_b1, "second": data_b2,
                                         "exchanges": len(state4["exchanges"])}
        issuer4.shutdown(); issuer4.server_close()
        upstream4 = read_log(log4)
        all_exchanges = exchanges1 + list(state2["exchanges"]) + list(state3["exchanges"]) + list(state4["exchanges"])
    finally:
        checker.shutdown(); checker.server_close()

    first = exchanges1[0] if exchanges1 else {}
    all_upstream = upstream1 + upstream2 + upstream3 + upstream4
    upstream_text = "\n".join(json.dumps(r) for r in all_upstream)
    ordering = evidence["ordering"]
    mcp_tool_decisions = [d for d in decisions if d["jti"] == "jti-mcp" and d["tool"]]
    ext_tool_decisions = [d for d in decisions if d["jti"] == "jti-ext" and d["tool"]]
    assertions = [e["assertion_claims"] for e in exchanges1]
    checks = {
        "expression_subject_source": bool(exchanges1) and first.get("subject_token") == tok_a
            and first["form"].get("subject_token_type") == JWT_TYPE,
        "private_key_jwt_client_auth": bool(exchanges1)
            and first.get("assertion_claims", {}).get("sub") == CLIENT_ID
            and first.get("assertion_header", {}).get("kid") == "gw-1"
            and first.get("assertion_header", {}).get("alg") == "RS256"
            and first["form"].get("client_assertion_type") == ASSERTION_TYPE
            and first["form"].get("grant_type") == GRANT
            and all("client_secret" not in e["form"] for e in all_exchanges),
        "assertion_fresh_per_exchange": len(assertions) > 1
            and len({a["jti"] for a in assertions}) == len(assertions)
            and all(e["form"].get("client_id") == CLIENT_ID for e in exchanges1)
            and all(a["exp"] - a["iat"] == 310 and a["iat"] == a["nbf"] for a in assertions)
            and all(10 <= e["received_at"] - a["iat"] <= 25 for e, a in zip(exchanges1, assertions)),
        "cache_hit_same_subject": evidence["cache_hit"]["exchanges"] == n_after_first == 1
            and evidence["cache_hit"]["data"] == evidence["first_call"]["data"],
        "cache_miss_distinct_subject": evidence["distinct_subject"]["exchanges"] == 2
            and bool(data3) and (data or {}).get("authorization") != data3["authorization"],
        "cache_key_includes_extra_params": evidence["extra_param_key"]["exchanges"] == 3
            and bool(datav) and datav["authorization"] != (data or {}).get("authorization"),
        "cache_key_includes_actor": evidence["actor"]["got"][:3] == ["ALLOWED"] * 3
            and evidence["actor"]["second"] == evidence["actor"]["first"]
            and evidence["actor"]["third"]["authorization"] != evidence["actor"]["first"]["authorization"],
        "cache_expires_in_honoured": evidence["expires_in"]["first"] == evidence["expires_in"]["second"]
            and evidence["expires_in"]["renew_after_s"] is not None
            and 13 <= evidence["expires_in"]["renew_after_s"] <= 20,
        "cache_safety_margin_exact": bool(evidence["safety_margin"]["first"])
            and evidence["safety_margin"]["first"]["authorization"] != evidence["safety_margin"]["second"]["authorization"]
            and evidence["expires_in"]["first"] == evidence["expires_in"]["second"],
        "cache_subject_exp_cap": evidence["subject_exp_cap"]["first"] == evidence["subject_exp_cap"]["second"]
            and evidence["subject_exp_cap"]["renew_after_s"] is not None
            and evidence["subject_exp_cap"]["renew_after_s"] < 15,
        "cache_default_ttl_fallback": evidence["default_ttl"]["first"] == evidence["default_ttl"]["second"]
            and evidence["default_ttl"]["renew_after_s"] is not None
            and 13 <= evidence["default_ttl"]["renew_after_s"] <= 20,
        "cache_defaults_when_omitted": evidence["backend_level"]["got"] == ["ALLOWED", "ALLOWED"]
            and evidence["backend_level"]["first"] == evidence["backend_level"]["second"]
            and evidence["backend_level"]["exchanges"] == 1,
        "cache_disabled_every_request": evidence["cache_disabled"]["exchanges"] > 2
            and evidence["cache_disabled"]["exchanges"] == evidence["cache_disabled"]["upstream_requests"]
            and evidence["cache_disabled"]["first"]["authorization"] != evidence["cache_disabled"]["second"]["authorization"],
        "backend_level_placement": evidence["backend_level"]["got"] == ["ALLOWED", "ALLOWED"],
        "upstream_authorization_exchanged": bool(data)
            and data["authorization"] == "Bearer " + first.get("access_token", "?")
            and all(r["headers"].get("authorization", "").startswith("Bearer stub-installation-token-") for r in all_upstream),
        "scope_jwt_never_upstream": bool(all_upstream) and not any(t in upstream_text for t in all_secrets),
        "actor_token_forwarded_and_stripped": evidence["actor"]["exchanges"] == 2
            and evidence["actor"]["actor_tokens"] == [actor1, actor2]
            and evidence["actor"]["actor_types"] == [ACCESS_TYPE] * 2
            and all("x-actor-token" not in r["headers"] for r in all_upstream),
        "actor_missing_fails_closed": evidence["actor"]["missing"] == {"got": "REFUSED", "delta_exchanges": 0, "delta_upstream": 0},
        "ordering_jwt_auth": all(ordering[k]["got"] == "REFUSED" and ordering[k]["delta_exchanges"] == 0
                                 and ordering[k]["delta_checker"] == 0 and ordering[k]["delta_upstream"] == 0
                                 for k in ("no_token", "expired")),
        "ordering_mcp_authorization": evidence["ordering_mcp_disabled"]["handshake_exchanges"] >= 1
            and evidence["ordering_mcp_disabled"]["got"] == "REFUSED"
            and "unknown resource" in evidence["ordering_mcp_disabled"]["payload"]
            and evidence["ordering_mcp_disabled"]["delta_exchanges"] == 0
            and evidence["ordering_mcp_disabled"]["delta_upstream"] == 0
            # extAuthz ran FIRST and allowed this exact RPC, so only
            # mcpAuthorization could have refused it — and with the cache
            # disabled, zero new exchanges proves backendAuth never ran.
            and len(mcp_tool_decisions) == 1 and mcp_tool_decisions[0]["verdict"] == 200
            and mcp_tool_decisions[0]["tool"] == "github_delete_file",
        "ordering_ext_authz": ordering["ext_authz"]["got"] == "REFUSED"
            and ordering["ext_authz"]["delta_exchanges"] == 0
            and ordering["ext_authz"]["delta_upstream"] == 0
            and len(ext_tool_decisions) == 1 and ext_tool_decisions[0]["verdict"] == 403,
        "exchange_failure_fail_closed": evidence["exchange_failure"]["got"] == "REFUSED"
            and evidence["exchange_failure"]["failures"] >= 1
            and evidence["exchange_failure"]["upstream_after"] == evidence["exchange_failure"]["upstream_before"],
    }
    return {
        "version": VERSION,
        "checks": checks,
        "assertion_claims": first.get("assertion_claims"),
        "exchange_form": first.get("form"),
        "config": evidence["config"],
        "evidence": evidence,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--binary", default=os.environ.get("AGENTGATEWAY_BINARY") or shutil.which("agentgateway"))
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    if not a.binary:
        ap.error("provide agentgateway 1.7.0 via --binary or AGENTGATEWAY_BINARY")
    with tempfile.TemporaryDirectory(prefix="karto-token-exchange-") as tmp:
        report = run(str(Path(a.binary).resolve()), Path(tmp))
    ok = all(report["checks"].values())
    for name, passed in report["checks"].items():
        print(("PASS" if passed else "FAIL"), "|", name)
    if not ok:
        print(json.dumps(report["evidence"], indent=2))
    text = json.dumps(report, indent=2) + "\n"
    if a.report:
        a.report.write_text(text)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()