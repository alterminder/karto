"""Spike: agentgateway enforces a graph-derived scope from a short-lived JWT.

Read-only. Starts a stub MCP server with pods_get, a local agentgateway 1.7.0
with jwtAuth, a coarse mcpAuthorization rule and an extAuthz scope checker,
signs tokens from the Pods of a saved answer path, and checks which calls the
gateway lets through. Exit code 0 means every case behaved as expected.

Usage: python spike.py --binary <agentgateway 1.7.0> --path-file <evidence/<run>/path_NNNN.rl>
"""
from __future__ import annotations

import argparse, asyncio, base64, json, socket, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from karto.evidence import export_nodes, read_regular

ISS, AUD = "karto-scope-issuer", "agentgateway"
# agentgateway 1.7.0 mcpAuthorization sees identity and tool name only (its own
# test_rbac_mcp_context_is_identity_only), so the argument check runs in an
# extAuthz HTTP service that receives the JSON-RPC body.
RULE = 'has(jwt.incident) && mcp.tool.name == "pods_get"'
SAFE_METHODS = {"initialize", "ping", "tools/list"}
STUB = '''
import sys
from fastmcp import FastMCP
mcp = FastMCP("stub-k8s")
@mcp.tool
def pods_get(namespace: str, name: str) -> dict:
    return {"kind": "Pod", "metadata": {"namespace": namespace, "name": name}}
mcp.run(transport="http", host="127.0.0.1", port=int(sys.argv[1]), show_banner=False)
'''


def free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def wait_port(port: int, seconds: float = 15) -> None:
    end = time.time() + seconds
    while time.time() < end:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise RuntimeError(f"port {port} never opened")


def scope_checker(public_key, decisions: list) -> ThreadingHTTPServer:
    """extAuthz HTTP service: verify the token, then allow tools/call only for
    the scoped (namespace, name) pairs in its claims."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            verdict, why = 403, "no token"
            # jwtAuth strips Authorization; the gateway forwards the verified
            # raw token in x-scope-token and the checker re-verifies it.
            raw = self.headers.get("x-scope-token", "")
            if raw:
                try:
                    claims = jwt.decode(raw, public_key, algorithms=["RS256"], audience=AUD, issuer=ISS, leeway=0)
                    rpc = json.loads(body) if body else None
                    # Fail closed: one JSON-RPC object per request (no batches,
                    # no missing or truncated body) and only known methods.
                    if not isinstance(rpc, dict):
                        why = "body is not one JSON-RPC object"
                    elif rpc.get("method") in SAFE_METHODS or str(rpc.get("method", "")).startswith("notifications/"):
                        verdict, why = 200, "not a tool call"
                    elif rpc.get("method") != "tools/call":
                        why = f"method {rpc.get('method')} not allowed"
                    else:
                        p = rpc.get("params") or {}
                        args = p.get("arguments") or {}
                        target = f"{args.get('namespace')}/{args.get('name')}"
                        if p.get("name") == "k8s_pods_get" and target in claims.get("pods", []):
                            verdict, why = 200, f"{target} in scope"
                        else:
                            why = f"{p.get('name')} {target} not in scope"
                except Exception as e:
                    why = f"{type(e).__name__}"
            decisions.append((verdict, why))
            self.send_response(verdict)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def b64(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()


def path_pods(path_file: Path) -> list[str]:
    data = read_regular(path_file, 64 << 20)
    nodes = export_nodes(data) if data else None
    if not nodes:
        raise SystemExit(f"cannot read nodes from {path_file}")
    return sorted(key for label, key in nodes if label == "Pod")


async def call(url: str, token: str | None, pod: str) -> str:
    ns, name = pod.split("/", 1)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with Client(StreamableHttpTransport(url, headers=headers)) as c:
            r = await c.call_tool("k8s_pods_get", {"namespace": ns, "name": name}, raise_on_error=False)
            return "ALLOWED" if not r.is_error else "REFUSED: " + " ".join(getattr(x, "text", "") for x in r.content)[:120]
    except Exception as e:  # the client raises on a refused session or call
        return f"REFUSED: {type(e).__name__}: {str(e)[:120]}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--binary", required=True)
    ap.add_argument("--path-file", required=True, type=Path)
    ap.add_argument("--outside-pod", default="mcgp-demo/kubernetes-mcp-655977cf69-sltkw")
    a = ap.parse_args()
    pods = path_pods(a.path_file)
    if not pods:
        raise SystemExit("the saved path has no Pod records")
    work = Path(tempfile.mkdtemp(prefix="scoped-gw-"))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = key.public_key().public_numbers()
    (work / "jwks.json").write_text(json.dumps({"keys": [{"kty": "RSA", "kid": "spike", "use": "sig", "alg": "RS256", "n": b64(pub.n), "e": b64(pub.e)}]}))
    sp, gp = free_port(), free_port()
    decisions: list = []
    checker = scope_checker(key.public_key(), decisions)
    (work / "stub.py").write_text(STUB)
    cfg = {
        "config": {"adminAddr": "off", "statsAddr": "off", "readinessAddr": "off"},
        "gateways": {"g": {"port": gp, "bindAddress": "127.0.0.1"}},
        "routes": [{
            "gateways": ["g"],
            "policies": {
                "jwtAuth": {"mode": "strict", "issuer": ISS, "audiences": [AUD], "jwks": {"file": str(work / "jwks.json")}},
                "mcpAuthorization": {"rules": [RULE]},
                "extAuthz": {"host": f"127.0.0.1:{checker.server_port}", "protocol": {"http": {"addRequestHeaders": {"x-scope-token": "jwt.rawToken.unredacted()"}}},
                             "includeRequestBody": {"maxRequestBytes": 65536}, "failureMode": "deny"},
            },
            "backends": [{"mcp": {"prefixMode": "always", "failureMode": "failClosed",
                                  "targets": [{"name": "k8s", "mcp": {"host": f"http://127.0.0.1:{sp}/mcp"}}]}}],
        }],
    }
    (work / "config.yaml").write_text(json.dumps(cfg))
    procs = []
    try:
        procs.append(subprocess.Popen([sys.executable, str(work / "stub.py"), str(sp)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        wait_port(sp)
        log = (work / "agw.log").open("w")
        procs.append(subprocess.Popen([a.binary, "-f", str(work / "config.yaml")], stdout=log, stderr=subprocess.STDOUT))
        wait_port(gp)
        now = int(time.time())
        def token(exp: int, **extra) -> str:
            claims = {"iss": ISS, "aud": AUD, "sub": "fixer", "iat": now, "exp": exp, **extra}
            return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "spike"})
        scoped = token(now + 1800, incident=a.path_file.parent.name, pods=pods)
        url = f"http://127.0.0.1:{gp}/mcp"
        cases = [
            ("pod in the saved path, scoped token", scoped, pods[0], "ALLOWED"),
            ("pod outside the path, scoped token", scoped, a.outside_pod, "REFUSED"),
            ("pod in the path, no token", None, pods[0], "REFUSED"),
            ("pod in the path, expired token", token(now - 600, incident="x", pods=pods), pods[0], "REFUSED"),
            ("pod in the path, token without incident claim", token(now + 1800, pods=pods), pods[0], "REFUSED"),
        ]
        print("scope pods:", pods)
        import urllib.request, urllib.error
        batch = json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "k8s_pods_get", "arguments": {"namespace": "mcgp-demo", "name": "x"}}}]).encode()
        req = urllib.request.Request(url, data=batch, method="POST", headers={"Authorization": f"Bearer {scoped}", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
        try:
            batch_status = urllib.request.urlopen(req, timeout=10).status
        except urllib.error.HTTPError as e:
            batch_status = e.code
        ok = batch_status == 403
        print(("PASS" if ok else "FAIL"), "| JSON-RPC batch with a scoped token | ->", batch_status)
        for label, tok, pod, want in cases:
            got = asyncio.run(call(url, tok, pod))
            passed = got.startswith(want)
            ok &= passed
            print(("PASS" if passed else "FAIL"), "|", label, "|", pod, "->", got)
        print("scope checker decisions:", decisions[-12:])
        print("agentgateway log tail:", (work / "agw.log").read_text()[-600:].replace("\n", " "))
        sys.exit(0 if ok else 1)
    finally:
        for p in procs:
            p.terminate()
            try: p.wait(5)
            except subprocess.TimeoutExpired: p.kill()


if __name__ == "__main__":
    main()
