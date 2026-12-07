"""Per-config Connections store isolation, collision refusal, and drift warnings."""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import yaml
from fastmcp import FastMCP

from karto import cli
from karto.config import Upstream
from karto.resources import config_identity, store_data_dir
from karto.serve import run_serve
from karto.store import DB_KEY_ENV, DB_NAME, is_encrypted_secret, open_store

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _write_config(
    path: Path,
    evidence_dir: Path,
    *,
    servers: tuple[str, ...] = ("github", "kubernetes"),
    headers: dict[str, str] | None = None,
    url: str | None = None,
) -> Path:
    upstreams: dict[str, dict] = {}
    for server in servers:
        if server == "github" and url is not None:
            entry: dict = {"prefix": "github", "url": url}
            if headers:
                entry["headers"] = headers
            upstreams[server] = entry
        else:
            upstreams[server] = {
                "prefix": server,
                "command": [sys.executable, "-m", "karto.stubs.fixtures", server],
            }
    cfg = {
        "mappings": str(ROOT / "mappings"),
        "node_cap": 500,
        "evidence_root": str(evidence_dir),
        "upstreams": upstreams,
    }
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


def _stdio_initialize_and_tools(
    config: Path, *, env: dict[str, str], data_dir: Path | None = None
) -> tuple[dict, set[str], str]:
    cmd = [
        sys.executable,
        "-m",
        "karto.cli",
        "serve",
        "--config",
        str(config),
        "--stdio",
        "--no-viewer",
    ]
    if data_dir is not None:
        cmd.extend(["--data-dir", str(data_dir)])
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={
            **env,
            "FASTMCP_LOG_LEVEL": "CRITICAL",
            "FASTMCP_SHOW_SERVER_BANNER": "false",
            "FASTMCP_ENABLE_RICH_LOGGING": "false",
        },
        text=True,
        bufsize=1,
    )

    def send(obj: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def read() -> dict:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        assert line.strip(), f"expected JSON-RPC line, stderr={proc.stderr.read() if proc.stderr else ''}"
        return json.loads(line)

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "isolation-test", "version": "1"},
                },
            }
        )
        init_resp = read()
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools_resp = read()
        tools = {tool["name"] for tool in tools_resp["result"]["tools"]}
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    stderr_text = proc.stderr.read() if proc.stderr is not None else ""
    return init_resp["result"], tools, stderr_text


def _clean_xdg_env(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "KARTO_DATA_DIR"}
    env["XDG_DATA_HOME"] = str(tmp_path / "xdg")
    return env


def test_store_data_dir_and_config_identity(tmp_path, monkeypatch):
    monkeypatch.delenv("KARTO_DATA_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    cfg_a = tmp_path / "a" / "proxy.yaml"
    cfg_b = tmp_path / "b" / "proxy.yaml"
    cfg_a.parent.mkdir()
    cfg_b.parent.mkdir()
    cfg_a.write_text("upstreams: {}\n", encoding="utf-8")
    cfg_b.write_text("upstreams: {}\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    dir_a_rel, per_a_rel = store_data_dir(Path("a") / "proxy.yaml")
    dir_a_abs, per_a_abs = store_data_dir(cfg_a)
    dir_b, per_b = store_data_dir(cfg_b)
    assert per_a_rel is True and per_a_abs is True and per_b is True
    assert dir_a_rel == dir_a_abs
    assert dir_a_abs != dir_b
    assert dir_a_abs.parent == tmp_path / "xdg" / "karto" / "data" / "stores"

    # Bundled demo ignores wheel path differences and stays stable.
    assert config_identity(tmp_path / "wheel-1" / "proxy.yaml", bundled=True) == "bundled"
    assert config_identity(tmp_path / "wheel-2" / "proxy.yaml", bundled=True) == "bundled"
    bundled_dir_1, per_bundled_1 = store_data_dir(tmp_path / "wheel-1" / "proxy.yaml", bundled=True)
    bundled_dir_2, per_bundled_2 = store_data_dir(tmp_path / "wheel-2" / "proxy.yaml", bundled=True)
    assert per_bundled_1 is True and per_bundled_2 is True
    assert bundled_dir_1 == bundled_dir_2 == tmp_path / "xdg" / "karto" / "data" / "stores" / "bundled"

    # Explicit --data-dir and KARTO_DATA_DIR stay flat.
    explicit_dir, per_exp = store_data_dir(cfg_a, explicit_data_dir=tmp_path / "flat")
    assert per_exp is False and explicit_dir == tmp_path / "flat"

    monkeypatch.setenv("KARTO_DATA_DIR", str(tmp_path / "env-flat"))
    env_dir, per_env = store_data_dir(cfg_a)
    assert per_env is False and env_dir == tmp_path / "env-flat"


def test_distinct_configs_under_xdg_get_isolated_stores(tmp_path):
    env = _clean_xdg_env(tmp_path)
    cfg_a = _write_config(tmp_path / "demo.yaml", tmp_path / "ev-a", servers=("github", "kubernetes"))
    cfg_b = _write_config(tmp_path / "homelab.yaml", tmp_path / "ev-b", servers=("grafana", "hubble"))

    init_a, tools_a, err_a = _stdio_initialize_and_tools(cfg_a, env=env)
    init_b, tools_b, err_b = _stdio_initialize_and_tools(cfg_b, env=env)

    assert "github_get_commit" in tools_a
    assert "kubernetes_pods_list" in tools_a
    assert "grafana_alerting_rules_read" not in tools_a

    assert "grafana_alerting_rules_read" in tools_b
    assert "hubble_flows_query" in tools_b
    assert "github_get_commit" not in tools_b

    assert "Startup notice" not in init_a["instructions"]
    assert "Startup notice" not in init_b["instructions"]
    assert "Warning:" not in err_a and "Warning:" not in err_b

    stores_root = tmp_path / "xdg" / "karto" / "data" / "stores"
    db_files = list(stores_root.glob("*/karto.db"))
    assert len(db_files) == 2


def test_different_config_on_explicit_data_dir_fails_on_start(tmp_path):
    env = _clean_xdg_env(tmp_path)
    shared = tmp_path / "shared-data"
    cfg_a = _write_config(tmp_path / "a.yaml", tmp_path / "ev-a", servers=("github", "kubernetes"))
    cfg_b = _write_config(tmp_path / "b.yaml", tmp_path / "ev-b", servers=("grafana", "hubble"))

    _, tools_a, _ = _stdio_initialize_and_tools(cfg_a, env=env, data_dir=shared)
    assert "github_get_commit" in tools_a
    db_before = (shared / DB_NAME).read_bytes()

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "karto.cli",
            "serve",
            "--config",
            str(cfg_b),
            "--stdio",
            "--no-viewer",
            "--data-dir",
            str(shared),
        ],
        input="",
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 2
    assert "serve refused to start:" in proc.stderr
    assert str(cfg_a.resolve()) in proc.stderr
    assert str(cfg_b.resolve()) in proc.stderr
    assert (shared / DB_NAME).read_bytes() == db_before


def test_connections_ui_edit_restarts_cleanly_without_warning(tmp_path, monkeypatch):
    monkeypatch.delenv("KARTO_DATA_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    env = _clean_xdg_env(tmp_path)
    cfg = _write_config(
        tmp_path / "proxy.yaml", tmp_path / "ev", servers=("github", "kubernetes", "grafana")
    )
    _, tools_1, _ = _stdio_initialize_and_tools(cfg, env=env)
    assert "github_get_commit" in tools_1

    store_dir, is_per = store_data_dir(cfg)
    assert is_per is True
    store = open_store(store_dir)
    try:
        store.save("github", {"enabled": False}, known=True)
    finally:
        store.close()

    init_2, tools_2, err_2 = _stdio_initialize_and_tools(cfg, env=env)
    assert "github_get_commit" not in tools_2
    assert "kubernetes_pods_list" in tools_2
    assert "grafana_alerting_rules_read" in tools_2
    assert "Startup notice" not in init_2["instructions"]
    assert "Warning:" not in err_2


def test_same_config_yaml_drift_warns_in_stderr_instructions_and_viewer(tmp_path):
    env = _clean_xdg_env(tmp_path)
    secret_sentinel = "super-secret-do-not-leak"
    env["KARTO_DRIFT_SECRET"] = secret_sentinel
    cfg_path = _write_config(
        tmp_path / "proxy.yaml",
        tmp_path / "ev",
        servers=("github", "kubernetes"),
        url="http://127.0.0.1:9/mcp",
        headers={"Authorization": "Bearer ${KARTO_DRIFT_SECRET}"},
    )
    _, _, err_1 = _stdio_initialize_and_tools(cfg_path, env=env)
    assert "Warning:" not in err_1

    # Change YAML upstreams on the same config file after seeding.
    _write_config(
        cfg_path,
        tmp_path / "ev",
        servers=("grafana", "hubble"),
    )

    init_2, tools_2, err_2 = _stdio_initialize_and_tools(cfg_path, env=env)
    assert "kubernetes_pods_list" in tools_2
    assert "grafana_alerting_rules_read" not in tools_2
    assert "Warning:" in err_2 and "changed since" in err_2
    assert "Startup notice (tell the user):" in init_2["instructions"]
    assert "changed since" in init_2["instructions"]
    assert secret_sentinel not in err_2 and secret_sentinel not in init_2["instructions"]

    # Over HTTP, the viewer's /api/connections carries the same notice while staying editable.
    proxy_port, viewer_port = _free_port(), _free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "karto.cli",
            "serve",
            "--config",
            str(cfg_path),
            "--http",
            "--port",
            str(proxy_port),
            "--viewer-port",
            str(viewer_port),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env={**env, "FASTMCP_LOG_LEVEL": "CRITICAL"},
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        payload = None
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{viewer_port}/api/connections", timeout=1) as resp:
                    if resp.status == 200:
                        payload = json.loads(resp.read().decode("utf-8"))
                        break
            except OSError:
                time.sleep(0.15)
        assert payload is not None
        assert payload["editable"] is True
        assert payload["note"] and "changed since" in payload["note"]
        assert secret_sentinel not in payload["note"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_legacy_store_untouched_and_bundled_demo_stays_quiet(tmp_path, monkeypatch, capsys):
    xdg = tmp_path / "xdg"
    monkeypatch.delenv("KARTO_DATA_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))

    legacy_dir = xdg / "karto" / "data"
    legacy_store = open_store(legacy_dir)
    with legacy_store.conn:
        legacy_store.conn.execute(
            "INSERT INTO upstreams (name, position, enabled, command, env, env_headers, auth_type, kind, routes)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "grafana",
                0,
                1,
                json.dumps([sys.executable, "-m", "karto.stubs.fixtures", "grafana"]),
                "[]",
                "[]",
                "none",
                "direct",
                "[]",
            ),
        )
        legacy_store.conn.execute("INSERT INTO meta VALUES ('connection_mode', 'direct')")
        legacy_store.conn.execute("INSERT INTO meta VALUES ('seeded', 'proxy.yaml')")
    legacy_store.close()
    legacy_bytes = (legacy_dir / DB_NAME).read_bytes()

    # 1. Explicit --data-dir opens the legacy DB cleanly without warnings.
    seen_instructions: list[str] = []
    monkeypatch.setattr(FastMCP, "run", lambda self, **kw: seen_instructions.append(self.instructions))
    cfg = _write_config(tmp_path / "homelab.yaml", tmp_path / "ev", servers=("github", "kubernetes"))
    assert run_serve(cfg, no_viewer=True, data_dir=legacy_dir) == 0
    err_explicit = capsys.readouterr().err
    assert "Warning:" not in err_explicit
    assert "Startup notice" not in seen_instructions[-1]

    # 2. Bundled demo uses stores/bundled, leaves legacy DB untouched, and does not emit the legacy notice.
    bundled_dir = tmp_path / "bundled-res"
    bundled_dir.mkdir()
    bundled_cfg = _write_config(bundled_dir / "proxy.yaml", tmp_path / "ev-bundled", servers=("github", "kubernetes"))
    monkeypatch.setattr("karto.serve.resolve_replay_config", lambda _: (bundled_cfg, True))
    assert run_serve(None, no_viewer=True) == 0
    err_bundled = capsys.readouterr().err
    assert "Warning:" not in err_bundled
    assert "Startup notice" not in seen_instructions[-1]
    assert (legacy_dir / "stores" / "bundled" / DB_NAME).is_file()
    assert (legacy_dir / DB_NAME).read_bytes() == legacy_bytes

    # 3. Real --config without --data-dir gets its own per-config store, leaves legacy untouched, and surfaces notice.
    monkeypatch.setattr("karto.serve.resolve_replay_config", lambda explicit: (Path(explicit), False))
    assert run_serve(cfg, no_viewer=True) == 0
    err_per_cfg = capsys.readouterr().err
    assert "Warning:" in err_per_cfg and "previous shared Connections store" in err_per_cfg
    assert "--data-dir" in err_per_cfg
    assert "Startup notice (tell the user):" in seen_instructions[-1]
    assert "previous shared Connections store" in seen_instructions[-1]
    assert (legacy_dir / DB_NAME).read_bytes() == legacy_bytes


def test_config_encrypt_secrets_config_flag_and_legacy_hint(tmp_path, monkeypatch, capsys):
    xdg = tmp_path / "xdg"
    monkeypatch.delenv("KARTO_DATA_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    key_b64 = base64.b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setenv(DB_KEY_ENV, key_b64)

    cfg = _write_config(tmp_path / "homelab.yaml", tmp_path / "ev", servers=("github", "kubernetes"))

    # Legacy DB exists while per-config DB does not yet -> prints --data-dir hint.
    legacy_dir = xdg / "karto" / "data"
    legacy_store = open_store(legacy_dir)
    legacy_store.seed((Upstream("grafana", "grafana", None, "http://127.0.0.1:9/mcp", ()),))
    legacy_store.close()

    rc_missing = cli.main(["config", "encrypt-secrets", "--config", str(cfg)])
    err_missing = capsys.readouterr().err
    assert rc_missing == 2
    assert "previous shared store exists" in err_missing
    assert f"--data-dir {legacy_dir}" in err_missing

    # Create and save a plaintext secret in the per-config store, then encrypt via --config.
    per_dir, is_per = store_data_dir(cfg)
    assert is_per is True
    monkeypatch.delenv(DB_KEY_ENV)
    store = open_store(per_dir)
    try:
        store.seed((Upstream("github", "github", None, "http://127.0.0.1:9/mcp", ()),), config_id=config_identity(cfg))
        store.save(
            "github",
            {"enabled": True, "url": "http://127.0.0.1:9/mcp", "auth_type": "bearer", "token": "plaintext-token-1234"},
            known=True,
        )
        assert not is_encrypted_secret(store.row("github")["secret"])
    finally:
        store.close()

    monkeypatch.setenv(DB_KEY_ENV, key_b64)
    rc_ok = cli.main(["config", "encrypt-secrets", "--config", str(cfg)])
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    assert "encrypted 1 secret(s)" in out_ok
    assert "1 from plaintext" in out_ok

    reopened = open_store(per_dir)
    try:
        assert is_encrypted_secret(reopened.row("github")["secret"])
        assert reopened.read_secret("github") == "plaintext-token-1234"
    finally:
        reopened.close()
