"""Run the authenticated agentgateway 1.7.0 replay and compare direct evidence."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
import yaml

VERSION = "1.7.0"
SHA256 = {
    "agentgateway-darwin-arm64": "34bfc961d0e459d0f89103100e61730d4b5d8e2151c851d33cd034a126eb2bfe",
    "agentgateway-linux-amd64": "1b2fc01a2de29ca113bbb6258b5cae7b1eb3c724071c09d687a449132f2f42f8",
    "agentgateway-linux-arm64": "85724a15dc9f5179fb6e2fd85b0ba2d4fea56dd289abb8bf8fefadc3bea8b89e",
}
ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
READS = [
    ("github_pull_request_read", {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42}),
    ("github_list_commits", {"owner": "demo", "repo": "shop"}),
    ("kubernetes_pods_list", {}),
    ("grafana_alerting_rules_read", {"operation": "get", "rule_uid": "checkout-high-5xx"}),
    ("kubernetes_events_list", {"namespace": "shop"}),
]
QUESTIONS = [
    ("PullRequest:42", "Pod"),
    ("Alert:CheckoutHigh5xx/shop/checkout-7f9c", "PullRequest"),
    ("Event:shop/payments-9a1b/BackOff", "ImageTag"),
]


def download(directory: Path) -> str:
    system = platform.system().lower()
    machine = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64"}.get(platform.machine())
    asset = f"agentgateway-{system}-{machine}"
    if asset not in SHA256:
        raise RuntimeError("supply --binary for this platform")
    url = f"https://github.com/agentgateway/agentgateway/releases/download/v{VERSION}/{asset}"
    with urlopen(url, timeout=60) as response:
        content = response.read()
    if hashlib.sha256(content).hexdigest() != SHA256[asset]:
        raise RuntimeError("official binary checksum mismatch")
    path = directory / asset
    path.write_bytes(content)
    path.chmod(0o700)
    return str(path)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def server(command: list[str], port: int, env: dict, log: Path):
    with log.open("w") as output:
        proc = subprocess.Popen(command, cwd=ROOT, env=env, stdout=output, stderr=output)
        try:
            deadline = time.monotonic() + 20
            while True:
                if proc.poll() is not None:
                    raise RuntimeError(f"server exited: {log.read_text()}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    if time.monotonic() > deadline:
                        raise RuntimeError(f"server did not start: {log.read_text()}")
                    time.sleep(0.05)
            yield
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


async def exercise(gateway_url: str, proxy_url: str, direct_url: str, token: str) -> dict:
    import httpx2

    async with httpx2.AsyncClient() as http:
        response = await http.post(gateway_url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert response.status_code in (401, 403), "gateway accepted missing API key"
    report = {"version": VERSION, "unauthenticated_denied": True}
    transport = StreamableHttpTransport(gateway_url, headers={"Authorization": "Bearer " + token})
    async with Client(transport) as gateway, Client(proxy_url) as proxy, Client(direct_url) as direct:
        tools = await gateway.list_tools()
        by_name = {t.name: t for t in tools}
        direct_tools = {t.name: t for t in await direct.list_tools()}
        for name, _ in READS:
            assert name in by_name
            assert by_name[name].annotations == direct_tools[name].annotations
            assert by_name[name].annotations.read_only_hint is True
        report["annotations_preserved"] = True
        report["gateway_tools"] = sorted(by_name)
        assert "github_create_branch" not in by_name
        from mcp.shared.exceptions import MCPError

        try:
            await gateway.call_tool("github_create_branch", {"owner": "demo", "repo": "shop", "branch": "never-created"})
        except MCPError as exc:
            assert str(exc) == "unknown resource", str(exc)
        else:
            raise AssertionError("gateway write reached upstream")
        report["gateway_write_denied"] = True
        write = await proxy.call_tool("gateway_github_create_branch", {"owner": "demo", "repo": "shop", "branch": "never-created"}, raise_on_error=False)
        assert write.is_error, "proxy accepted a write"
        report["proxy_write_denied"] = True
        for name, args in READS:
            actual = await proxy.call_tool("gateway_" + name, args)
            expected = await direct.call_tool(name, args)
            assert actual.content == expected.content, name
        for start, end in QUESTIONS:
            answer = await proxy.call_tool("graph_path", {"start": start, "end_type": end})
            assert answer.data["found"], start
        report["paths_found"] = len(QUESTIONS)
        queries = [
            "MATCH (n) WHERE NOT n:ToolCall RETURN labels(n)[0] AS label, n.key AS key, properties(n) AS props",
            "MATCH (a)-[r]->(b) WHERE type(r) <> 'OBSERVED' RETURN labels(a)[0] AS a, a.key AS ak, type(r) AS type, labels(b)[0] AS b, b.key AS bk",
        ]
        for query in queries:
            actual = (await proxy.call_tool("graph_query", {"query": query})).data
            expected = (await direct.call_tool("graph_query", {"query": query})).data
            assert actual["rows"] and not actual["truncated"] and not expected["truncated"]
            assert sorted(json.dumps(r, sort_keys=True) for r in actual["rows"]) == sorted(json.dumps(r, sort_keys=True) for r in expected["rows"])
        report["graph_matches_direct"] = True
    return report


def run(binary: str, directory: Path) -> dict:
    version = json.loads(subprocess.check_output([binary, "--version"], text=True))
    if version["version"] != VERSION:
        raise RuntimeError(f"expected agentgateway {VERSION}, got {version['version']}")
    gateway_port, proxy_port, direct_port = free_port(), free_port(), free_port()
    token = secrets.token_urlsafe(32)
    env = {**os.environ, "KARTO_GATEWAY_TOKEN": token, "KARTO_STUB_WRITE_LOG": str(directory / "writes.log")}
    config = yaml.safe_load((HERE / "config.yaml").read_text())
    listener = config["gateways"]["replay"]
    listener["port"] = gateway_port
    listener["apiKey"]["keys"][0]["keyHash"] = "sha256:" + hashlib.sha256(token.encode()).hexdigest()
    for target in config["routes"][0]["backends"][0]["mcp"]["targets"]:
        target["stdio"] = {"cmd": sys.executable, "args": ["-m", "karto.stubs.fixtures", target["name"]]}
    gateway_config = directory / "agentgateway.yaml"
    gateway_config.write_text(yaml.safe_dump(config))
    gateway_url = f"http://127.0.0.1:{gateway_port}/mcp"
    proxy = yaml.safe_load((HERE / "proxy.yaml").read_text())
    proxy["mappings"] = str(ROOT / "mappings")
    proxy["evidence_root"] = str(directory / "gateway-evidence")
    proxy["upstreams"]["gateway"]["url"] = gateway_url
    proxy_config = directory / "proxy.yaml"
    proxy_config.write_text(yaml.safe_dump(proxy))
    direct = yaml.safe_load((ROOT / "proxy.yaml").read_text())
    direct["mappings"] = str(ROOT / "mappings")
    direct["evidence_root"] = str(directory / "direct-evidence")
    for name, upstream in direct["upstreams"].items():
        upstream["command"] = [sys.executable, "-m", "karto.stubs.fixtures", name]
    direct_config = directory / "direct.yaml"
    direct_config.write_text(yaml.safe_dump(direct))
    with ExitStack() as stack:
        stack.enter_context(server([binary, "-f", str(gateway_config)], gateway_port, env, directory / "gateway.log"))
        for name, path, port in [("proxy", proxy_config, proxy_port), ("direct", direct_config, direct_port)]:
            command = [sys.executable, "-m", "karto.cli", "serve", "--config", str(path), "--http", "--port", str(port), "--no-viewer", "--data-dir", str(directory / (name + "-data"))]
            stack.enter_context(server(command, port, env, directory / (name + ".log")))
        result = asyncio.run(exercise(gateway_url, f"http://127.0.0.1:{proxy_port}/mcp", f"http://127.0.0.1:{direct_port}/mcp", token))
        assert not (directory / "writes.log").exists(), "a fixture write was dispatched"
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=os.environ.get("AGENTGATEWAY_BINARY") or shutil.which("agentgateway"))
    parser.add_argument("--download", action="store_true", help="download the official binary and verify its repository-pinned SHA-256 before use")
    parser.add_argument("--report", type=Path, help="write the verified result as JSON")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="karto-agentgateway-") as temporary:
        directory = Path(temporary)
        binary = download(directory) if args.download else args.binary
        if not binary:
            parser.error("provide agentgateway 1.7.0 via --binary or --download")
        report = run(str(Path(binary).resolve()), directory)
    text = json.dumps(report, indent=2) + "\n"
    if args.report:
        args.report.write_text(text)
    print(text, end="")


if __name__ == "__main__":
    main()
