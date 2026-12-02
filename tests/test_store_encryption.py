"""Encryption at rest for stored upstream secrets in karto.db."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import stat
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastmcp import Client

from karto.cli import main as cli_main
from karto.config import ProxyRuntime, load_settings
from karto.connections import ConnectionsAPI, LiveSession
from karto.snapshot import session_snapshot
from karto.store import (
    DB_KEY_ENV,
    DB_KEY_FILE_ENV,
    DB_NAME,
    ENC_PREFIX,
    StoreKeyError,
    is_encrypted_secret,
    load_db_key,
    open_store,
    to_upstream,
)
from test_connections import _echo_key, _upstream

ROOT = Path(__file__).resolve().parents[1]
SECRET_A = "ghp_cb12_alpha_secret_token_0001"
SECRET_B = "glsa_cb12_beta_header_value_0002"
SECRET_C = "mcgp_cb12_gamma_token_value_0003"
SECRET_REPLACED = "ghp_cb12_replacement_token_0004"


def _make_key_b64() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def _make_key_urlsafe() -> str:
    return Fernet.generate_key().decode("ascii")


def _make_key_hex() -> str:
    return os.urandom(32).hex()


# -- key loading --------------------------------------------------------------


@pytest.mark.parametrize("key_factory", [_make_key_b64, _make_key_urlsafe, _make_key_hex])
def test_round_trip_with_env_key_formats(tmp_path, monkeypatch, caplog, key_factory):
    key_str = key_factory()
    monkeypatch.setenv(DB_KEY_ENV, key_str)
    monkeypatch.delenv(DB_KEY_FILE_ENV, raising=False)
    caplog.set_level(logging.WARNING)

    data = tmp_path / "data"
    store = open_store(data)
    try:
        assert store.encrypted is True
        store.save(
            "github",
            {"enabled": True, "url": "http://127.0.0.1:9/mcp", "auth_type": "bearer", "token": SECRET_A},
            known=True,
        )
        store.save(
            "grafana",
            {
                "enabled": True,
                "url": "http://127.0.0.1:10/mcp",
                "auth_type": "header",
                "header_name": "X-Api-Key",
                "token": SECRET_B,
            },
            known=True,
        )
        raw_github = store.row("github")["secret"]
        raw_grafana = store.row("grafana")["secret"]
        assert is_encrypted_secret(raw_github) and raw_github.startswith(ENC_PREFIX)
        assert is_encrypted_secret(raw_grafana) and raw_grafana.startswith(ENC_PREFIX)
        assert SECRET_A not in raw_github and SECRET_B not in raw_grafana
        # Re-saving produces a fresh ciphertext (random nonce).
        store.save("github", {"token": SECRET_A}, known=True)
        assert store.row("github")["secret"] != raw_github
    finally:
        store.close()

    # Never auto-creates a key file beside karto.db; DB file holds no plaintext.
    assert [p.name for p in data.iterdir()] == [DB_NAME]
    raw_bytes = (data / DB_NAME).read_bytes()
    assert SECRET_A.encode() not in raw_bytes
    assert SECRET_B.encode() not in raw_bytes

    # Reopen with the same key: decrypts identically.
    reopened = open_store(data)
    try:
        assert reopened.read_secret("github") == SECRET_A
        assert reopened.read_secret("grafana") == SECRET_B
        upstreams = {u.name: u for u in reopened.enabled_upstreams()}
        assert upstreams["github"].secret_headers == (("Authorization", f"Bearer {SECRET_A}"),)
        assert upstreams["grafana"].secret_headers == (("X-Api-Key", SECRET_B),)
    finally:
        reopened.close()

    # Key configured -> no unencrypted warning; key and secrets never logged.
    assert "unencrypted" not in caplog.text
    for sensitive in (key_str, SECRET_A, SECRET_B):
        assert sensitive not in caplog.text


@pytest.mark.parametrize("mode", ["raw32", "b64", "hex", "k8s_symlink"])
def test_round_trip_with_key_file(tmp_path, monkeypatch, mode):
    monkeypatch.delenv(DB_KEY_ENV, raising=False)
    key_bytes = os.urandom(32)
    key_dir = tmp_path / "secrets"
    key_dir.mkdir(mode=0o700)
    if mode == "raw32":
        key_file = key_dir / "db.key"
        key_file.write_bytes(key_bytes)
        key_file.chmod(0o400)
    elif mode == "b64":
        key_file = key_dir / "db.key"
        key_file.write_text(base64.b64encode(key_bytes).decode("ascii") + "\n", encoding="ascii")
        key_file.chmod(0o600)
    elif mode == "hex":
        key_file = key_dir / "db.key"
        key_file.write_text(key_bytes.hex() + "\n", encoding="ascii")
        key_file.chmod(0o600)
    else:
        # Simulate Kubernetes Secret mount: db.key -> ..data/db.key -> ..ts/db.key
        real_dir = key_dir / "..2026_11_22"
        real_dir.mkdir()
        real_file = real_dir / "db.key"
        real_file.write_text(base64.urlsafe_b64encode(key_bytes).decode("ascii"), encoding="ascii")
        real_file.chmod(0o440)
        (key_dir / "..data").symlink_to(real_dir.name)
        key_file = key_dir / "db.key"
        key_file.symlink_to("..data/db.key")

    monkeypatch.setenv(DB_KEY_FILE_ENV, str(key_file))
    data = tmp_path / "data"
    store = open_store(data)
    try:
        store.save(
            "github",
            {"enabled": True, "url": "http://127.0.0.1:9/mcp", "auth_type": "bearer", "token": SECRET_A},
            known=True,
        )
    finally:
        store.close()

    assert [p.name for p in data.iterdir()] == [DB_NAME]
    assert SECRET_A.encode() not in (data / DB_NAME).read_bytes()

    reopened = open_store(data)
    try:
        assert reopened.read_secret("github") == SECRET_A
    finally:
        reopened.close()


def test_key_loading_rejects_bad_configurations_without_echo(tmp_path):
    key_str = _make_key_b64()
    missing = tmp_path / "does-not-exist.key"
    bad_file = tmp_path / "bad.key"
    bad_secret = "not-a-valid-32-byte-key-value-canary"
    bad_file.write_text(bad_secret, encoding="utf-8")
    bad_file.chmod(0o600)
    huge_file = tmp_path / "huge.key"
    huge_file.write_bytes(b"A" * 512)
    huge_file.chmod(0o600)

    # Empty strings count as unset (Docker Compose `${KARTO_DB_KEY:-}`).
    assert load_db_key({DB_KEY_ENV: "", DB_KEY_FILE_ENV: "  "}) is None

    # Both set -> error.
    with pytest.raises(StoreKeyError, match="not both"):
        load_db_key({DB_KEY_ENV: key_str, DB_KEY_FILE_ENV: str(bad_file)})

    # Missing file -> error, never auto-created.
    with pytest.raises(StoreKeyError, match="could not be read"):
        load_db_key({DB_KEY_FILE_ENV: str(missing)})
    assert not missing.exists()

    # Directory -> error.
    with pytest.raises(StoreKeyError, match="regular file"):
        load_db_key({DB_KEY_FILE_ENV: str(tmp_path)})

    # Oversized file -> error.
    with pytest.raises(StoreKeyError, match="too large"):
        load_db_key({DB_KEY_FILE_ENV: str(huge_file)})

    # Malformed env key and file key -> error without echoing the value.
    with pytest.raises(StoreKeyError) as env_exc:
        load_db_key({DB_KEY_ENV: bad_secret})
    assert bad_secret not in str(env_exc.value)

    with pytest.raises(StoreKeyError) as file_exc:
        load_db_key({DB_KEY_FILE_ENV: str(bad_file)})
    assert bad_secret not in str(file_exc.value)


# -- no-key warning -----------------------------------------------------------


def test_no_key_behaves_as_before_and_logs_one_warning(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv(DB_KEY_ENV, raising=False)
    monkeypatch.delenv(DB_KEY_FILE_ENV, raising=False)
    caplog.set_level(logging.WARNING, logger="karto.store")

    data = tmp_path / "data"
    store = open_store(data)
    try:
        assert store.encrypted is False
        store.save(
            "github",
            {"enabled": True, "url": "http://127.0.0.1:9/mcp", "auth_type": "bearer", "token": SECRET_A},
            known=True,
        )
        assert store.row("github")["secret"] == SECRET_A
        assert store.read_secret("github") == SECRET_A
    finally:
        store.close()

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "unencrypted" in warnings[0]
    assert SECRET_A not in warnings[0]
    assert [p.name for p in data.iterdir()] == [DB_NAME]


# -- wrong key / missing key / tampering --------------------------------------


def test_wrong_key_and_missing_key_fail_closed_never_fallback(tmp_path, monkeypatch):
    key_a = _make_key_b64()
    key_b = _make_key_b64()
    monkeypatch.setenv(DB_KEY_ENV, key_a)
    monkeypatch.delenv(DB_KEY_FILE_ENV, raising=False)

    data = tmp_path / "data"
    store = open_store(data)
    try:
        store.save(
            "github",
            {"enabled": True, "url": "http://127.0.0.1:9/mcp", "auth_type": "bearer", "token": SECRET_A},
            known=True,
        )
        encrypted_row = store.row("github")
    finally:
        store.close()

    # Standalone to_upstream without cipher refuses encrypted rows.
    with pytest.raises(StoreKeyError, match="encrypted"):
        to_upstream(encrypted_row)

    # Wrong key fails closed with a clear error, never echoing key or secret.
    monkeypatch.setenv(DB_KEY_ENV, key_b)
    with pytest.raises(StoreKeyError, match="wrong key") as exc:
        open_store(data)
    assert key_a not in str(exc.value) and key_b not in str(exc.value) and SECRET_A not in str(exc.value)

    # Missing key on a DB containing encrypted rows fails closed.
    monkeypatch.delenv(DB_KEY_ENV, raising=False)
    with pytest.raises(StoreKeyError, match="encrypted"):
        open_store(data)

    # `karto serve` exits cleanly with code 2 when key is wrong.
    proc = subprocess.run(
        [sys.executable, "-m", "karto.cli", "serve",
         "--config", str(ROOT / "proxy.yaml"), "--no-viewer", "--data-dir", str(data)],
        input="", capture_output=True, text=True, timeout=60,
        env={**os.environ, DB_KEY_ENV: key_b, "FASTMCP_LOG_LEVEL": "CRITICAL"},
    )
    assert proc.returncode == 2
    assert "wrong key" in proc.stderr
    assert key_b not in proc.stderr and SECRET_A not in proc.stderr

    # Copying ciphertext to another upstream row fails AAD authentication.
    monkeypatch.setenv(DB_KEY_ENV, key_a)
    store = open_store(data)
    try:
        ct = store.row("github")["secret"]
        with store.conn:
            store.conn.execute(
                "INSERT INTO upstreams (name, position, enabled, url, auth_type, secret)"
                " VALUES ('grafana', 1, 1, 'http://127.0.0.1:10/mcp', 'bearer', ?)",
                (ct,),
            )
    finally:
        store.close()
    with pytest.raises(StoreKeyError, match="wrong key"):
        open_store(data)


# -- mixed legacy plaintext rows & migration ----------------------------------


def test_mixed_legacy_plaintext_rows_and_migration_cli(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    # Step 1: create legacy plaintext rows with no key.
    monkeypatch.delenv(DB_KEY_ENV, raising=False)
    monkeypatch.delenv(DB_KEY_FILE_ENV, raising=False)
    store = open_store(data)
    try:
        store.save(
            "github",
            {"enabled": True, "url": "http://127.0.0.1:9/mcp", "auth_type": "bearer", "token": SECRET_A},
            known=True,
        )
        store.save(
            "grafana",
            {
                "enabled": True,
                "url": "http://127.0.0.1:10/mcp",
                "auth_type": "header",
                "header_name": "X-Custom-Auth",
                "token": SECRET_B,
            },
            known=True,
        )
        store.save(
            "kubernetes",
            {"enabled": True, "url": "http://127.0.0.1:11/mcp", "auth_type": "none"},
            known=True,
        )
    finally:
        store.close()

    # Step 2: enable key; old plaintext rows still read, new writes encrypt.
    key_str = _make_key_b64()
    monkeypatch.setenv(DB_KEY_ENV, key_str)
    store = open_store(data)
    try:
        assert store.read_secret("github") == SECRET_A
        assert store.read_secret("grafana") == SECRET_B
        assert not is_encrypted_secret(store.row("github")["secret"])
        store.save(
            "hubble",
            {"enabled": True, "url": "http://127.0.0.1:12/mcp", "auth_type": "bearer", "token": SECRET_C},
            known=True,
        )
        hubble_before = store.row("hubble")["secret"]
        assert is_encrypted_secret(hubble_before)
    finally:
        store.close()

    # Wrong key on migration refuses and leaves DB untouched.
    wrong_key = _make_key_b64()
    monkeypatch.setenv(DB_KEY_ENV, wrong_key)
    rc = cli_main(["config", "encrypt-secrets", "--data-dir", str(data)])
    captured = capsys.readouterr()
    assert rc == 2
    assert "wrong key" in captured.err
    assert wrong_key not in captured.err and SECRET_C not in captured.err

    # No key on migration refuses.
    monkeypatch.delenv(DB_KEY_ENV, raising=False)
    rc = cli_main(["config", "encrypt-secrets", "--data-dir", str(data)])
    captured = capsys.readouterr()
    assert rc == 2 and "requires" in captured.err

    # Missing DB directory refuses without creating karto.db.
    missing_dir = tmp_path / "empty"
    monkeypatch.setenv(DB_KEY_ENV, key_str)
    rc = cli_main(["config", "encrypt-secrets", "--data-dir", str(missing_dir)])
    assert rc == 2 and not (missing_dir / DB_NAME).exists()

    # Step 3: run one-shot migration with the right key.
    rc = cli_main(["config", "encrypt-secrets", "--data-dir", str(data)])
    captured = capsys.readouterr()
    assert rc == 0
    assert "encrypted 3 secret(s)" in captured.out
    assert "2 from plaintext, 1 re-encrypted" in captured.out
    for sensitive in (key_str, SECRET_A, SECRET_B, SECRET_C):
        assert sensitive not in captured.out and sensitive not in captured.err

    # After VACUUM, zero plaintext secrets remain anywhere in karto.db, mode 0600.
    db_path = data / DB_NAME
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    raw_bytes = db_path.read_bytes()
    for secret in (SECRET_A, SECRET_B, SECRET_C):
        assert secret.encode() not in raw_bytes

    # Every row is encrypted (hubble got a fresh nonce) and reads back identically.
    store = open_store(data)
    try:
        for name, expected in (("github", SECRET_A), ("grafana", SECRET_B), ("hubble", SECRET_C)):
            assert is_encrypted_secret(store.row(name)["secret"])
            assert store.read_secret(name) == expected
        assert store.row("hubble")["secret"] != hubble_before
        assert store.row("kubernetes")["secret"] is None
    finally:
        store.close()


def test_migration_cannot_overwrite_a_concurrent_save(tmp_path, monkeypatch):
    """PR #93 finding: the snapshot and the rewrite must share one write lock.

    Two connections stand in for the running proxy and the migration CLI. The
    migration is held in the window between its snapshot and its UPDATEs while
    the other connection replaces the token; the replacement has to survive.
    """
    data = tmp_path / "data"
    monkeypatch.delenv(DB_KEY_ENV, raising=False)
    monkeypatch.delenv(DB_KEY_FILE_ENV, raising=False)
    legacy = open_store(data)
    try:
        legacy.save(
            "github",
            {"enabled": True, "url": "http://127.0.0.1:9/mcp", "auth_type": "bearer", "token": SECRET_A},
            known=True,
        )
        legacy.save(
            "grafana",
            {"enabled": True, "url": "http://127.0.0.1:10/mcp", "auth_type": "bearer", "token": SECRET_B},
            known=True,
        )
    finally:
        legacy.close()

    key_str = _make_key_b64()
    monkeypatch.setenv(DB_KEY_ENV, key_str)
    migration = open_store(data)
    proxy = open_store(data)
    # The second connection waits out the migration's write lock instead of
    # failing fast, which is what a live proxy does during a migration.
    proxy.conn.execute("PRAGMA busy_timeout=30000")
    failures: list[BaseException] = []
    in_window = threading.Event()

    real_rows = migration.rows

    def snapshot_then_hold():
        rows = real_rows()
        in_window.set()
        time.sleep(0.5)
        return rows

    monkeypatch.setattr(migration, "rows", snapshot_then_hold)
    try:
        def run_migration() -> None:
            try:
                migration.encrypt_secrets()
            except BaseException as exc:  # reported through the join below
                failures.append(exc)

        worker = threading.Thread(target=run_migration)
        worker.start()
        assert in_window.wait(5.0), "encrypt_secrets never reached its snapshot"
        # The proxy replaces the credential while the migration is mid-flight.
        proxy.save("github", {"token": SECRET_REPLACED}, known=True)
        worker.join(30.0)
        assert not worker.is_alive() and not failures

        assert proxy.read_secret("github") == SECRET_REPLACED
        assert migration.read_secret("github") == SECRET_REPLACED
        # The migration still ran to completion: the untouched tile migrated too.
        assert proxy.read_secret("grafana") == SECRET_B
        assert is_encrypted_secret(proxy.row("grafana")["secret"])
        for secret in (SECRET_A, SECRET_B):
            assert secret.encode() not in (data / DB_NAME).read_bytes()
    finally:
        migration.close()
        proxy.close()


# -- Connections Test & HMAC credential fingerprint invariance ---------------


def test_encrypted_store_works_with_connections_test_and_preserves_cb1_fingerprint(
    tmp_path, monkeypatch
):
    data = tmp_path / "data"
    args = {"owner": "demo", "repo": "shop", "sha": "1c1c15b53360a54ddf089e56e7153f1ad769fa10"}

    def run_once(key_env: str | None) -> tuple[str, dict]:
        if key_env is None:
            monkeypatch.delenv(DB_KEY_ENV, raising=False)
        else:
            monkeypatch.setenv(DB_KEY_ENV, key_env)
        monkeypatch.delenv(DB_KEY_FILE_ENV, raising=False)

        with _echo_key("auth") as url:
            store = open_store(data)
            try:
                store.save(
                    "github",
                    {"enabled": True, "url": url, "auth_type": "bearer", "token": SECRET_A},
                    known=True,
                )
                upstreams = store.enabled_upstreams()
                settings = replace(
                    load_settings(ROOT / "proxy.yaml"),
                    upstreams=upstreams,
                    evidence_root=tmp_path / "evidence",
                )
                runtime = ProxyRuntime(settings, data_dir=data)
                try:
                    async def call():
                        async with Client(runtime.proxy) as client:
                            res = await client.call_tool("get_commit", args)
                            assert SECRET_A in str(res)

                    asyncio.run(call())
                    snap = session_snapshot(runtime)
                    records = [
                        json.loads(line)
                        for line in (runtime.ledger.directory / "calls.jsonl").read_text().splitlines()
                    ]
                    call_rec = next(r for r in records if r["record"] == "tool_call")
                    return call_rec["credentials"][0]["fingerprint"], snap
                finally:
                    runtime.close()
            finally:
                store.close()

    fp_plain, snap_plain = run_once(None)
    key_str = _make_key_b64()
    fp_enc, snap_enc = run_once(key_str)

    # The HMAC credential fingerprint is computed over the sent plaintext credential and
    # must not change when the store encrypts secrets at rest.
    fp_key = (data / "credential-fingerprint.key").read_bytes()
    expected_fp = hmac.new(fp_key, SECRET_A.encode("utf-8"), hashlib.sha256).hexdigest()[:12]
    assert fp_plain == expected_fp
    assert fp_enc == expected_fp
    assert key_str not in json.dumps(snap_enc) and SECRET_A not in json.dumps(snap_enc)


def test_connections_test_uses_decrypted_secret(tmp_path, monkeypatch):
    monkeypatch.setenv(DB_KEY_ENV, _make_key_b64())
    monkeypatch.delenv(DB_KEY_FILE_ENV, raising=False)

    with _upstream(token=SECRET_A) as url:
        store = open_store(tmp_path / "data")
        try:
            store.save(
                "github",
                {"enabled": True, "url": url, "auth_type": "bearer", "token": SECRET_A},
                known=True,
            )
            assert is_encrypted_secret(store.row("github")["secret"])
            settings = replace(
                load_settings(ROOT / "proxy.yaml"),
                evidence_root=tmp_path / "evidence",
                upstreams=store.enabled_upstreams(),
            )
            live = LiveSession(settings, data_dir=tmp_path / "data")
            api = ConnectionsAPI(live=live, store=store)
            try:
                result = asyncio.run(api._test({"name": "github"}))
                assert result["test"]["ok"] is True
                assert result["test"]["tools"] == 2
            finally:
                live.close()
        finally:
            store.close()


def test_a_printable_32_byte_key_file_warns_that_it_looks_like_a_password(tmp_path, caplog):
    typed = tmp_path / "typed.key"
    typed.write_bytes(b"correct-horse-battery-staple-123")  # 32 printable bytes
    typed.chmod(0o600)
    random_key = tmp_path / "random.key"
    random_key.write_bytes(b"\x00" + os.urandom(31))
    random_key.chmod(0o600)
    with caplog.at_level(logging.WARNING):
        assert len(load_db_key({"KARTO_DB_KEY_FILE": str(random_key)})) == 32
        assert "password" not in caplog.text
        assert load_db_key({"KARTO_DB_KEY_FILE": str(typed)}) == typed.read_bytes()
    assert "password" in caplog.text
