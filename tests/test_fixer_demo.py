"""Regression tests for ``karto demo --fixer`` and pinned agentgateway resolution."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from karto import agentgateway
from karto.cli import main
from karto.demo import run_demo

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _request(port: int, path: str) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def test_resolve_binary_unsupported_platform_names_flag(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENTGATEWAY_BINARY", raising=False)
    monkeypatch.setattr(agentgateway.platform, "system", lambda: "Windows")
    monkeypatch.setattr(agentgateway.platform, "machine", lambda: "AMD64")
    with pytest.raises(RuntimeError) as exc:
        agentgateway.resolve_binary(flag="--fixer", cache_dir=tmp_path)
    message = str(exc.value)
    assert "--fixer" in message
    assert "AGENTGATEWAY_BINARY" in message


def test_resolve_binary_rejects_bad_checksum_and_writes_nothing(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENTGATEWAY_BINARY", raising=False)
    monkeypatch.setattr(agentgateway.platform, "system", lambda: "Linux")
    monkeypatch.setattr(agentgateway.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(
        agentgateway,
        "urlopen",
        lambda url, timeout=120: io.BytesIO(b"tampered binary"),
    )
    out = io.StringIO()
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        agentgateway.resolve_binary(cache_dir=tmp_path, stream=out)
    assert "Downloading agentgateway v1.7.0" in out.getvalue()
    assert not list(tmp_path.iterdir())


def test_resolve_binary_downloads_caches_and_reuses_verified_copy(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENTGATEWAY_BINARY", raising=False)
    monkeypatch.setattr(agentgateway.platform, "system", lambda: "Linux")
    monkeypatch.setattr(agentgateway.platform, "machine", lambda: "aarch64")
    payload = b"fake-verified-binary"
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setitem(agentgateway.SHA256, "agentgateway-linux-arm64", digest)
    calls = []

    def fake_urlopen(url, timeout=120):
        calls.append(url)
        return io.BytesIO(payload)

    monkeypatch.setattr(agentgateway, "urlopen", fake_urlopen)
    first_out = io.StringIO()
    first = agentgateway.resolve_binary(cache_dir=tmp_path, stream=first_out)
    assert Path(first).is_file() and len(calls) == 1
    assert "Downloading agentgateway v1.7.0" in first_out.getvalue()

    second_out = io.StringIO()
    second = agentgateway.resolve_binary(cache_dir=tmp_path, stream=second_out)
    assert second == first and len(calls) == 1
    assert "Using cached agentgateway v1.7.0" in second_out.getvalue()


def test_cli_demo_fixer_returns_2_on_missing_override(monkeypatch, capsys):
    monkeypatch.setenv("AGENTGATEWAY_BINARY", "/nonexistent/agentgateway-v1.7.0")
    code = main(["demo", "--fixer", "--no-viewer", "--exit"])
    _, err = capsys.readouterr()
    assert code == 2
    assert "--fixer" in err and "AGENTGATEWAY_BINARY" in err


def test_loopback_fixer_stack_closes_checker_on_config_write_failure(monkeypatch, tmp_path):
    """If config writing fails (e.g. read-only work dir), the scope-check
    listening socket must be closed and its thread must not remain alive."""
    from karto import fixer_demo, scope_issuer

    _, jwks_path = scope_issuer.keygen(tmp_path / "keys")
    rules_path = ROOT / "examples" / "scoped-gateway" / "scope-rules.yaml"
    work = tmp_path / "readonly-work"
    work.mkdir()
    created: list = []
    real_make_server = fixer_demo.make_server

    def tracking_make_server(*args, **kwargs):
        srv = real_make_server(*args, **kwargs)
        created.append(srv)
        return srv

    monkeypatch.setattr(fixer_demo, "make_server", tracking_make_server)
    work.chmod(0o500)
    try:
        with pytest.raises(OSError):
            with fixer_demo._loopback_fixer_stack(
                binary="/nonexistent/agentgateway",
                jwks_path=jwks_path,
                rules_path=rules_path,
                work=work,
            ):
                pass
    finally:
        work.chmod(0o700)

    assert len(created) == 1
    srv = created[0]
    assert srv.fileno() == -1, "scope-check socket was left open"
    with socket.socket() as sock:
        assert sock.connect_ex(("127.0.0.1", srv.server_port)) != 0
    assert not any(
        t.name == "mcgp-demo-scope-check" and t.is_alive()
        for t in threading.enumerate()
    ), "mcgp-demo-scope-check thread was left running"


def test_demo_fixer_end_to_end(tmp_path):
    """Full investigate -> fix_scope -> handoff_bundle -> manual issue-token ->
    agentgateway v1.7.0 + scope-check + stub writer single-session fixer flow,
    with viewer snapshot verification and clean exit."""
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")

    port = _free_port()
    result: dict[str, int] = {}
    buffer = io.StringIO()

    def _run():
        with contextlib.redirect_stdout(buffer):
            result["code"] = run_demo(
                ROOT / "proxy.yaml",
                evidence_root=tmp_path,
                viewer_port=port,
                no_viewer=False,
                step_delay=0.1,
                exit_after=True,
                fixer=True,
            )

    worker = threading.Thread(target=_run)
    worker.start()
    seen_fixer: dict | None = None
    deadline = time.monotonic() + 90
    try:
        while time.monotonic() < deadline and worker.is_alive():
            try:
                status, body = _request(port, "/api/graph")
            except OSError:
                time.sleep(0.1)
                continue
            if status == 200:
                snap = json.loads(body)
                if snap.get("fixer_demo") and len(snap["fixer_demo"].get("steps", [])) >= 7:
                    seen_fixer = snap["fixer_demo"]
                    break
            time.sleep(0.1)
    finally:
        worker.join(timeout=90)

    out = buffer.getvalue()
    assert not worker.is_alive(), "demo --fixer --exit did not terminate"
    assert result.get("code") == 0, out
    assert "[FAIL]" not in out, out
    assert "DEMO OK" in out
    assert "stub writer — no cluster is touched" in out
    assert "(a) allowed restart: kubernetes_pods_delete(shop/checkout-7f9c)" in out
    assert "(b) out-of-scope delete refused: kubernetes_pods_delete(shop/payments-9a1b)" in out
    assert "JSON-RPC -32001" in out
    assert "(c) replay of same delete refused: kubernetes_pods_delete(shop/checkout-7f9c)" in out
    assert "token already used" in out
    assert "(d) post-refusal read succeeded: kubernetes_pods_get(shop/checkout-7f9c)" in out
    assert "stub writer observed only the one approved delete" in out
    assert "(e) post-action health check: action_check(shop/checkout)" in out
    assert "overall=pass" in out

    # Viewer served the fixer step list with honest stub-writer labeling and no JWT.
    assert seen_fixer is not None, "viewer never served the completed fixer_demo payload"
    assert seen_fixer["label"] == "stub writer — no cluster is touched"
    assert seen_fixer["deployment"] == "shop/checkout"
    assert seen_fixer["pod"] == "shop/checkout-7f9c"
    assert seen_fixer["approved_action"] == "Deployment:shop/checkout:restart"
    step_ids = [s["id"] for s in seen_fixer["steps"]]
    assert step_ids == ["scope", "token", "restart", "out_of_scope", "replay", "read_after", "health_check"]
    assert seen_fixer["steps"][-1]["outcome"] == "pass"
    assert "eyJ" not in json.dumps(seen_fixer), "JWT leaked into viewer snapshot"

    # Evidence directory contains the handoff bundle, issued audit record (no token),
    # and the digest-protected post-action health check.
    (run_dir,) = list(tmp_path.iterdir())
    issued_dir = run_dir / "handoff" / "issued"
    assert issued_dir.is_dir()
    audit_files = list(issued_dir.glob("*.json"))
    assert len(audit_files) == 1
    audit_text = audit_files[0].read_text(encoding="utf-8")
    assert "eyJ" not in audit_text
    audit = json.loads(audit_text)
    assert audit["decision"] == "issued" and audit["mode"] == "manual"
    assert (run_dir / "action_check_0001.json").is_file()
    bundle_dir = run_dir / "handoff" / seen_fixer["scope_id"]
    assert (bundle_dir / "action_check_0001.json").is_file()
    assert (bundle_dir / "action_checks.jsonl").is_file()
