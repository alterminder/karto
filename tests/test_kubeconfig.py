"""Tests for kubeconfig preparation and Compose k8s profile seeding."""

from __future__ import annotations

import base64
import os
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

import pytest
import yaml

import karto.kubeconfig as kubeconfig_mod
from karto.config import load_settings
from karto.kubeconfig import (
    KubeconfigError,
    main as kubeconfig_main,
    prepare_kubeconfig_dict,
    prepare_kubeconfig_file,
)
from karto.store import open_store

ROOT = Path(__file__).resolve().parents[1]


def _base_kubeconfig(
    server: str = "https://127.0.0.1:54321",
    *,
    extra_cluster: dict | None = None,
    user: dict | None = None,
) -> dict:
    cluster = {
        "server": server,
        "certificate-authority-data": base64.b64encode(b"fake-ca").decode("ascii"),
        **(extra_cluster or {}),
    }
    user_entry = (
        user
        if user is not None
        else {
            "client-certificate-data": base64.b64encode(b"fake-cert").decode("ascii"),
            "client-key-data": base64.b64encode(b"fake-key").decode("ascii"),
        }
    )
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "kind-demo",
        "clusters": [{"name": "kind-demo", "cluster": cluster}],
        "contexts": [
            {
                "name": "kind-demo",
                "context": {"cluster": "kind-demo", "user": "kind-demo"},
            }
        ],
        "users": [{"name": "kind-demo", "user": user_entry}],
    }


@pytest.mark.parametrize(
    ("raw_server", "expected_server", "expected_tls"),
    [
        ("https://127.0.0.1:54321", "https://host.docker.internal:54321", "127.0.0.1"),
        ("https://localhost:6443", "https://host.docker.internal:6443", "localhost"),
        ("https://0.0.0.0:6443/k8s", "https://host.docker.internal:6443/k8s", "0.0.0.0"),
        ("https://[::1]:6443", "https://host.docker.internal:6443", "::1"),
        ("http://127.0.0.1:8080", "http://host.docker.internal:8080", None),
        ("https://kubernetes.docker.internal:6443", "https://kubernetes.docker.internal:6443", None),
        ("https://k8s.example.com:6443", "https://k8s.example.com:6443", None),
    ],
)
def test_rewrite_server_and_tls_server_name(raw_server, expected_server, expected_tls):
    prepared, summary = prepare_kubeconfig_dict(_base_kubeconfig(raw_server))
    cluster = prepared["clusters"][0]["cluster"]
    assert cluster["server"] == expected_server
    assert cluster.get("tls-server-name") == expected_tls
    assert summary["server"] == expected_server
    assert summary["tls_server_name"] == expected_tls


def test_existing_tls_server_name_is_preserved():
    prepared, summary = prepare_kubeconfig_dict(
        _base_kubeconfig("https://127.0.0.1:6443", extra_cluster={"tls-server-name": "apiserver.local"})
    )
    cluster = prepared["clusters"][0]["cluster"]
    assert cluster["server"] == "https://host.docker.internal:6443"
    assert cluster["tls-server-name"] == "apiserver.local"
    assert summary["tls_server_name"] == "apiserver.local"


def test_context_override_and_minification_ignores_unrelated_exec_context():
    cfg = _base_kubeconfig("https://127.0.0.1:6443")
    cfg["current-context"] = "eks-prod"
    cfg["clusters"].append({"name": "eks-prod", "cluster": {"server": "https://eks.example.com"}})
    cfg["contexts"].append({"name": "eks-prod", "context": {"cluster": "eks-prod", "user": "eks-user"}})
    cfg["users"].append(
        {
            "name": "eks-user",
            "user": {"exec": {"command": "aws", "args": ["eks", "get-token"]}},
        }
    )

    prepared, summary = prepare_kubeconfig_dict(cfg, context="kind-demo")
    assert summary["context"] == "kind-demo"
    assert prepared["current-context"] == "kind-demo"
    assert [c["name"] for c in prepared["contexts"]] == ["kind-demo"]
    assert [c["name"] for c in prepared["clusters"]] == ["kind-demo"]
    assert [u["name"] for u in prepared["users"]] == ["kind-demo"]


def test_flattens_file_referenced_certs_and_token(tmp_path):
    (tmp_path / "ca.crt").write_bytes(b"CA-BYTES")
    (tmp_path / "client.crt").write_bytes(b"CERT-BYTES")
    (tmp_path / "client.key").write_bytes(b"KEY-BYTES")
    (tmp_path / "token").write_text("bearer-token-value\n", encoding="utf-8")

    src = tmp_path / "config"
    raw = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "local",
        "clusters": [
            {
                "name": "local",
                "cluster": {
                    "server": "https://127.0.0.1:6443",
                    "certificate-authority": "ca.crt",
                },
            }
        ],
        "contexts": [{"name": "local", "context": {"cluster": "local", "user": "local"}}],
        "users": [
            {
                "name": "local",
                "user": {
                    "client-certificate": str(tmp_path / "client.crt"),
                    "client-key": "client.key",
                    "tokenFile": "token",
                },
            }
        ],
    }
    original_text = yaml.safe_dump(raw, sort_keys=False)
    src.write_text(original_text, encoding="utf-8")
    dst = tmp_path / "out" / "config"

    prepare_kubeconfig_file(src, dst)

    # Source kubeconfig must never be modified.
    assert src.read_text(encoding="utf-8") == original_text
    assert stat.S_IMODE(dst.stat().st_mode) == 0o600

    written = yaml.safe_load(dst.read_text(encoding="utf-8"))
    cluster = written["clusters"][0]["cluster"]
    user = written["users"][0]["user"]
    assert "certificate-authority" not in cluster
    assert base64.b64decode(cluster["certificate-authority-data"]) == b"CA-BYTES"
    assert "client-certificate" not in user and "client-key" not in user and "tokenFile" not in user
    assert base64.b64decode(user["client-certificate-data"]) == b"CERT-BYTES"
    assert base64.b64decode(user["client-key-data"]) == b"KEY-BYTES"
    assert user["token"] == "bearer-token-value"


@pytest.mark.parametrize("kind", ["certificate-authority", "tokenFile"])
def test_missing_external_file_gives_private_minified_flatten_hint(tmp_path, kind):
    cfg = _base_kubeconfig("https://127.0.0.1:6443")
    if kind == "certificate-authority":
        del cfg["clusters"][0]["cluster"]["certificate-authority-data"]
        cfg["clusters"][0]["cluster"]["certificate-authority"] = "/nonexistent/minikube/ca.crt"
    else:
        cfg["users"][0]["user"] = {"tokenFile": "/nonexistent/token"}

    with pytest.raises(KubeconfigError) as excinfo:
        prepare_kubeconfig_dict(cfg, base_dir=tmp_path)
    message = str(excinfo.value)
    assert "mktemp" in message
    assert "0600" in message
    assert "--context=kind-demo" in message
    assert "--minify" in message
    assert "--raw" in message
    assert "--flatten" in message
    assert "KUBECONFIG_PATH" in message
    assert "rm -f" in message
    assert "/tmp/kubeconfig-flat" not in message


def test_exec_plugin_rejected_with_clear_guidance_and_no_secret_leak(tmp_path, capsys):
    secret_env = "SUPER_SECRET_AWS_SESSION_TOKEN_VALUE"
    cfg = _base_kubeconfig(
        "https://eks.example.com",
        user={
            "exec": {
                "apiVersion": "client.authentication.k8s.io/v1beta1",
                "command": "/usr/local/bin/aws",
                "args": ["eks", "get-token", "--cluster-name", "prod"],
                "env": [{"name": "AWS_SESSION_TOKEN", "value": secret_env}],
            }
        },
    )
    src = tmp_path / "eks-config"
    dst = tmp_path / "out-config"
    src.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    rc = kubeconfig_main(["--in", str(src), "--out", str(dst)])
    err = capsys.readouterr().err
    assert rc == 1
    assert not dst.exists()
    assert "in-container auth plugins" in err
    assert "kubernetes-mcp-server" in err
    assert "Connections" in err
    assert "aws" in err
    assert secret_env not in err


def test_auth_provider_plugin_rejected():
    cfg = _base_kubeconfig(
        "https://gke.example.com",
        user={"auth-provider": {"name": "gcp", "config": {"access-token": "secret-token"}}},
    )
    with pytest.raises(KubeconfigError) as excinfo:
        prepare_kubeconfig_dict(cfg)
    msg = str(excinfo.value)
    assert "in-container auth plugins" in msg
    assert "Connections" in msg
    assert "secret-token" not in msg


@pytest.mark.parametrize("loader", [kubeconfig_mod._CSafeLoader, yaml.SafeLoader])
def test_malformed_yaml_reports_line_column_without_leaking_credentials(
    tmp_path, monkeypatch, capsys, loader
):
    monkeypatch.setattr(kubeconfig_mod, "_CSafeLoader", loader)
    secret = "SECRET_TOKEN_SHOULD_NEVER_PRINT_987654"
    src = tmp_path / "bad-config"
    dst = tmp_path / "out-config"
    src.write_text(
        f'apiVersion: v1\nkind: Config\nusers:\n- name: u\n  user:\n    token: "{secret}\n',
        encoding="utf-8",
    )

    rc = kubeconfig_main(["--in", str(src), "--out", str(dst)])
    captured = capsys.readouterr()
    assert rc == 1
    assert not dst.exists()
    assert "is not valid YAML" in captured.err
    assert "line " in captured.err and "column " in captured.err
    assert secret not in captured.err
    assert secret not in captured.out


def test_compose_prep_mount_boundary_with_minikube_external_files(tmp_path):
    """Cross the real Compose mount boundary using an image built from this checkout."""
    if shutil.which("docker") is None:
        pytest.skip("docker CLI is not installed")
    daemon = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=15)
    if daemon.returncode != 0:
        pytest.skip("docker daemon is not reachable")

    ca_secret = "SYNTHETIC-CA-SECRET-DO-NOT-ECHO"
    key_secret = "SYNTHETIC-KEY-SECRET-DO-NOT-ECHO"
    ca_file = tmp_path / "ca.crt"
    cert_file = tmp_path / "client.crt"
    key_file = tmp_path / "client.key"
    ca_file.write_text(ca_secret, encoding="utf-8")
    cert_file.write_text("SYNTHETIC-CERT", encoding="utf-8")
    key_file.write_text(key_secret, encoding="utf-8")

    external_cfg = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "minikube",
        "clusters": [
            {
                "name": "minikube",
                "cluster": {
                    "server": "https://127.0.0.1:54321",
                    "certificate-authority": str(ca_file),
                },
            }
        ],
        "contexts": [{"name": "minikube", "context": {"cluster": "minikube", "user": "minikube"}}],
        "users": [
            {
                "name": "minikube",
                "user": {
                    "client-certificate": str(cert_file),
                    "client-key": str(key_file),
                },
            }
        ],
    }
    raw_path = tmp_path / "minikube-config"
    raw_path.write_text(yaml.safe_dump(external_cfg, sort_keys=False), encoding="utf-8")

    run_id = uuid.uuid4().hex[:8]
    project = f"karto-prep-test-{run_id}"
    image_tag = f"karto-kubeconfig-test:{run_id}"
    override = tmp_path / "override.yaml"
    override.write_text(
        yaml.safe_dump({"services": {"kubeconfig-prep": {"image": image_tag}}}, sort_keys=False),
        encoding="utf-8",
    )
    base_cmd = [
        "docker",
        "compose",
        "-f",
        str(ROOT / "compose.yaml"),
        "-f",
        str(override),
        "-p",
        project,
        "--profile",
        "k8s",
    ]
    built = False
    try:
        # Build this checkout once under an isolated tag so the test never runs
        # against a stale `latest` image and never overwrites shared local tags.
        build = subprocess.run(
            ["docker", "build", "-t", image_tag, str(ROOT)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=600,
        )
        assert build.returncode == 0, build.stdout + build.stderr
        built = True

        # 1. Unflattened external-file config fails across the real container mount boundary
        #    with the private minified host-flatten instructions.
        fail = subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "kubeconfig-prep"],
            cwd=ROOT,
            env={**os.environ, "KUBECONFIG_PATH": str(raw_path), "KUBE_CONTEXT": ""},
            capture_output=True,
            text=True,
            timeout=60,
        )
        combined = fail.stdout + fail.stderr
        assert fail.returncode == 1, combined
        assert "certificate-authority" in combined
        assert "mktemp" in combined
        assert "0600" in combined
        assert "--context=minikube" in combined
        assert "--minify" in combined and "--raw" in combined and "--flatten" in combined
        assert "rm -f" in combined
        assert "/tmp/kubeconfig-flat" not in combined
        assert ca_secret not in combined and key_secret not in combined

        # 2. Flattening on the host into a private 0600 copy succeeds inside Compose.
        flat_path = tmp_path / "minikube-flat"
        prepare_kubeconfig_file(raw_path, flat_path)
        assert stat.S_IMODE(flat_path.stat().st_mode) == 0o600
        # Restore the loopback server so the container prep performs the real rewrite.
        flat_data = yaml.safe_load(flat_path.read_text(encoding="utf-8"))
        flat_data["clusters"][0]["cluster"]["server"] = "https://127.0.0.1:54321"
        flat_data["clusters"][0]["cluster"].pop("tls-server-name", None)
        flat_path.write_text(yaml.safe_dump(flat_data, sort_keys=False), encoding="utf-8")

        ok = subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "kubeconfig-prep"],
            cwd=ROOT,
            env={**os.environ, "KUBECONFIG_PATH": str(flat_path), "KUBE_CONTEXT": ""},
            capture_output=True,
            text=True,
            timeout=60,
        )
        ok_out = ok.stdout + ok.stderr
        assert ok.returncode == 0, ok_out
        assert "https://host.docker.internal:54321" in ok_out
        assert "tls-server-name=127.0.0.1" in ok_out
        assert ca_secret not in ok_out and key_secret not in ok_out
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v"],
            cwd=ROOT,
            capture_output=True,
            timeout=60,
        )
        if built:
            subprocess.run(
                ["docker", "image", "rm", "-f", image_tag],
                cwd=ROOT,
                capture_output=True,
                timeout=60,
            )


def test_k8s_seed_config_without_github_env_seeds_kubernetes_only(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("KARTO_REPOSITORY", raising=False)

    settings = load_settings(ROOT / "compose" / "proxy.k8s.yaml")
    assert settings.repositories == ()
    by_name = {u.name: u for u in settings.upstreams}
    assert by_name["kubernetes"].enabled is True
    assert by_name["kubernetes"].url == "http://kubernetes:8080/mcp"
    assert by_name["github"].enabled is False

    store = open_store(tmp_path / "data")
    try:
        assert store.seed(settings.upstreams, settings.connection_mode) is True
        assert [u.name for u in store.enabled_upstreams()] == ["kubernetes"]
        assert store.row("github")["enabled"] == 0
    finally:
        store.close()


def test_k8s_seed_config_with_github_env_and_repo_pin(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "ghp_testtoken1234567890")
    monkeypatch.setenv("KARTO_REPOSITORY", "Owner/Demo-Repo")

    settings = load_settings(ROOT / "compose" / "proxy.k8s.yaml")
    assert settings.repo_roles() == {"owner/demo-repo": "app"}
    by_name = {u.name: u for u in settings.upstreams}
    assert by_name["kubernetes"].enabled is True
    assert by_name["github"].enabled is True

    store = open_store(tmp_path / "data")
    try:
        assert store.seed(settings.upstreams, settings.connection_mode) is True
        assert [u.name for u in store.enabled_upstreams()] == ["kubernetes", "github"]
    finally:
        store.close()


def test_k8s_seed_config_rejects_invalid_mcgp_repository(monkeypatch):
    monkeypatch.setenv("KARTO_REPOSITORY", "not-a-valid-repo")
    with pytest.raises(ValueError, match="KARTO_REPOSITORY"):
        load_settings(ROOT / "compose" / "proxy.k8s.yaml")


def test_compose_yaml_keeps_all_published_ports_on_loopback_and_safe_reseed_docs():
    compose_text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    compose = yaml.safe_load(compose_text)
    services = compose["services"]
    assert {"proxy", "kubeconfig-prep", "kubernetes", "proxy-k8s"} <= set(services)
    for name, svc in services.items():
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), f"{name} publishes non-loopback port {port!r}"
    assert services["kubernetes"]["image"] == "ghcr.io/containers/kubernetes-mcp-server:v0.1.3"
    assert "host.docker.internal:host-gateway" in services["kubernetes"]["extra_hosts"]
    assert "kubernetes.docker.internal:host-gateway" in services["kubernetes"]["extra_hosts"]
    # Reseed instructions must never recommend `down -v` (which wipes karto-evidence and replay karto-data).
    for path in (ROOT / "compose.yaml", ROOT / "compose" / "proxy.k8s.yaml", ROOT / "README.md"):
        assert "compose --profile k8s down -v" not in path.read_text(encoding="utf-8")
