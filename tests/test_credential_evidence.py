import asyncio
import base64
import hashlib
import hmac
import json
import re
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp import Client

from karto.config import ProxyRuntime, Upstream, load_settings
from karto.snapshot import session_snapshot
from karto.tool_routing import GatewayRoute
from test_connections import _echo_key

ROOT = Path(__file__).resolve().parents[1]
SECRET = "ordinary-passphrase-one"
OTHER = "ordinary-passphrase-two"
ARGS = {"owner": "demo", "repo": "shop", "sha": "1c1c15b53360a54ddf089e56e7153f1ad769fa10"}


def test_fingerprint_key_is_private_persistent_and_install_specific(tmp_path):
    from karto.store import credential_fingerprint_key

    data = tmp_path / "data"
    with ThreadPoolExecutor(max_workers=8) as pool:
        keys = list(pool.map(lambda _: credential_fingerprint_key(data), range(16)))
    assert len(set(keys)) == 1
    assert len(keys[0]) == 32
    assert credential_fingerprint_key(data) == keys[0]
    assert credential_fingerprint_key(tmp_path / "other") != keys[0]
    assert stat.S_IMODE((data / "credential-fingerprint.key").stat().st_mode) == 0o600
    assert stat.S_IMODE(data.stat().st_mode) == 0o700


@pytest.mark.parametrize("header,kind,gateway", [
    ("Authorization", "bearer", False),
    ("X-Api-Key", "x-api-key", False),
    ("X-Custom", "x-custom", False),
    ("Authorization", "bearer", True),
    (None, "none", False),
])
def test_call_evidence_fingerprints_the_sent_credential(tmp_path, header, kind, gateway):
    data = tmp_path / "data"
    fingerprints = []
    with _echo_key("auth") as url:
        for secret in (SECRET, SECRET, OTHER):
            value = f"Bearer {secret}" if header == "Authorization" else secret
            name = "gateway" if gateway else "github"
            upstream = Upstream(
                name, name, None, url, (),
                secret_headers=((header, value),) if header else (),
                kind="gateway" if gateway else "direct",
                routes=(GatewayRoute(server="github", names=("get_commit",)),) if gateway else (),
            )
            settings = replace(load_settings(ROOT / "proxy.yaml"), upstreams=(upstream,), evidence_root=tmp_path / "evidence")
            runtime = ProxyRuntime(settings, data_dir=data)

            async def scenario():
                async with Client(runtime.proxy) as client:
                    result = await client.call_tool("gateway_get_commit" if gateway else "get_commit", ARGS)
                    if header in ("Authorization", "X-Api-Key"):
                        assert secret in str(result)
                    await client.call_tool("graph_path", {"start": "Commit:demo/shop@" + ARGS["sha"], "end_type": "PullRequest"})

            try:
                asyncio.run(scenario())
                snapshot = session_snapshot(runtime)
            finally:
                runtime.close()
            records = [json.loads(line) for line in (runtime.ledger.directory / "calls.jsonl").read_text().splitlines()]
            call = next(r for r in records if r["record"] == "tool_call")
            assert call["upstream"] == name
            assert call["server"] == "github"
            assert call["credentials"][0]["kind"] == kind
            fingerprint = call["credentials"][0]["fingerprint"]
            if header:
                key = (data / "credential-fingerprint.key").read_bytes()
                assert fingerprint == hmac.new(key, secret.encode(), hashlib.sha256).hexdigest()[:12]
                assert re.fullmatch(r"[a-f0-9]{12}", fingerprint)
            else:
                assert fingerprint == "none"
            fingerprints.append(fingerprint)
            node = next(n["props"] for n in snapshot["nodes"] if n["labels"] == ["ToolCall"])
            assert node["credential_kinds"] == [kind]
            assert node["credential_fingerprints"] == [fingerprint]
            assert node["upstream"] == name
            assert node["call_id"] == call["call_id"]
            serialized = json.dumps(records) + json.dumps(snapshot)
            assert secret not in serialized and secret[:8] not in serialized
            for path in runtime.ledger.directory.iterdir():
                assert secret.encode() not in path.read_bytes()
    assert fingerprints[0] == fingerprints[1]
    if header:
        assert fingerprints[0] != fingerprints[2]


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("scheme", ["Bearer", "Basic"])
def test_forwarded_callers_are_isolated_and_configured_auth_wins(tmp_path, configured, scheme):
    import httpx2
    from fastmcp.client.transports import StreamableHttpTransport

    def credential(secret):
        return base64.b64encode(("demo:" + secret).encode()).decode() if scheme == "Basic" else secret

    with _echo_key("auth") as url:
        upstream = Upstream("github", "github", None, url, (),
                            secret_headers=(("Authorization", scheme + " " + credential(SECRET)),) if configured else ())
        settings = replace(load_settings(ROOT / "proxy.yaml"), upstreams=(upstream,), evidence_root=tmp_path / "evidence")
        runtime = ProxyRuntime(settings, data_dir=tmp_path / "data")
        app = runtime.proxy.http_app()

        def factory(**kwargs):
            return httpx2.AsyncClient(transport=httpx2.ASGITransport(app), **kwargs)

        async def scenario():
            async def call(secret):
                transport = StreamableHttpTransport("http://proxy/mcp", headers={"authorization": scheme + " " + credential(secret)}, httpx_client_factory=factory)
                async with Client(transport) as client:
                    result = await client.call_tool("get_commit", ARGS)
                    assert (SECRET if configured else secret) in str(result)
            async with app.router.lifespan_context(app):
                await asyncio.gather(call(SECRET), call(OTHER))

        try:
            asyncio.run(scenario())
            snapshot = session_snapshot(runtime)
        finally:
            runtime.close()
        key = (tmp_path / "data" / "credential-fingerprint.key").read_bytes()
        calls = [json.loads(line) for line in (runtime.ledger.directory / "calls.jsonl").read_text().splitlines()]
        actual = [c["credentials"][0]["fingerprint"] for c in calls if c["record"] == "tool_call"]
        expected = [hmac.new(key, credential(s).encode(), hashlib.sha256).hexdigest()[:12] for s in (SECRET, SECRET if configured else OTHER)]
        assert sorted(actual) == sorted(expected)
        assert SECRET not in json.dumps(snapshot) and OTHER not in json.dumps(snapshot)


@pytest.mark.parametrize("bad", [b"", b"short", b"x" * 33])
def test_invalid_fingerprint_key_is_not_replaced(tmp_path, bad):
    from karto.store import credential_fingerprint_key

    path = tmp_path / "credential-fingerprint.key"
    path.write_bytes(bad)
    path.chmod(0o600)
    with pytest.raises(ValueError, match="32 bytes"):
        credential_fingerprint_key(tmp_path)
    assert path.read_bytes() == bad


def _forwarded_rotation_runtime(tmp_path, url):
    upstream = Upstream("github", "github", None, url, (), kind="direct")
    settings = replace(load_settings(ROOT / "proxy.yaml"), upstreams=(upstream,), evidence_root=tmp_path / "evidence")
    return ProxyRuntime(settings, data_dir=tmp_path / "data")


def test_forwarded_rotation_never_leaks_an_evicted_value_end_to_end(tmp_path):
    import httpx2
    from fastmcp.client.transports import StreamableHttpTransport

    first = "ordinary-passphrase-0000"
    tokens = [first] + [f"ordinary-passphrase-{i:04d}" for i in range(1, 301)]
    with _echo_key("auth-sticky") as url:
        runtime = _forwarded_rotation_runtime(tmp_path, url)
        app = runtime.proxy.http_app()

        def factory(**kwargs):
            return httpx2.AsyncClient(transport=httpx2.ASGITransport(app), **kwargs)

        async def call(secret, tool="get_commit", args=ARGS):
            transport = StreamableHttpTransport(
                "http://proxy/mcp", headers={"authorization": "Bearer " + secret},
                httpx_client_factory=factory,
            )
            async with Client(transport) as client:
                return await client.call_tool(tool, args)

        async def scenario():
            async with app.router.lifespan_context(app):
                await call(tokens[0])
                for start in range(1, len(tokens), 25):
                    await asyncio.gather(*(call(token) for token in tokens[start:start + 25]))
                await call(tokens[-1], "pull_request_read",
                           {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42})
                await call(tokens[-1], "graph_path",
                           {"start": "Commit:demo/shop@" + ARGS["sha"], "end_type": "PullRequest"})

        try:
            asyncio.run(scenario())
            snapshot = session_snapshot(runtime)
        finally:
            runtime.close()
        serialized = json.dumps(snapshot) + json.dumps(list(runtime.recent_results))
        assert first not in serialized
        assert "ordinary-passphrase-" not in serialized
        assert (runtime.ledger.directory / "answers.jsonl").exists()
        assert (runtime.ledger.directory / "path_0001.rl").exists()
        for path in runtime.ledger.directory.iterdir():
            assert first.encode() not in path.read_bytes(), path.name
            assert b"ordinary-passphrase-" not in path.read_bytes(), path.name
        commit = next(n["props"] for n in snapshot["nodes"] if n["labels"] == ["Commit"])
        assert "[REDACTED]" in commit["message"]


@pytest.mark.parametrize("scheme,count", [("Bearer", 130), ("Basic", 65)])
def test_inflight_credential_survives_concurrent_rotation(tmp_path, scheme, count):
    import httpx2
    from fastmcp.client.transports import StreamableHttpTransport

    slow_secret = "slow-ordinary-passphrase-zero"

    def credential(secret):
        return base64.b64encode(("demo:" + secret).encode()).decode() if scheme == "Basic" else secret

    with _echo_key("auth-slow") as url:
        runtime = _forwarded_rotation_runtime(tmp_path, url)
        app = runtime.proxy.http_app()

        def factory(**kwargs):
            return httpx2.AsyncClient(transport=httpx2.ASGITransport(app), **kwargs)

        async def call(secret):
            transport = StreamableHttpTransport(
                "http://proxy/mcp", headers={"authorization": scheme + " " + credential(secret)},
                httpx_client_factory=factory,
            )
            async with Client(transport) as client:
                await client.call_tool("get_commit", ARGS)

        async def scenario():
            async with app.router.lifespan_context(app):
                slow = asyncio.create_task(call(slow_secret))
                for start in range(0, count, 25):
                    await asyncio.gather(*(
                        call(f"ordinary-passphrase-{i:04d}") for i in range(start, min(start + 25, count))
                    ))
                await slow

        try:
            asyncio.run(scenario())
            snapshot = session_snapshot(runtime)
        finally:
            runtime.close()
        forms = [slow_secret, credential(slow_secret), "demo:" + slow_secret]
        serialized = json.dumps(snapshot) + json.dumps(list(runtime.recent_results))
        for form in forms:
            assert form not in serialized
        assert "ordinary-passphrase-" not in serialized
        for path in runtime.ledger.directory.iterdir():
            for form in forms:
                assert form.encode() not in path.read_bytes(), path.name
