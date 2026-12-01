from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import ipaddress
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from karto.cli import main
from karto.handoff import verify_evidence

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures/homelab"
SHA = "5d72f4f5d56731458b37b859ba19e1bfcaa5ba95"
POD = "mcgp-demo/checkout-c5d468fff-bfz7l"
FREIGHT = "mcgp/04653c5b4f93543318ca34e29f4a55efd84674bc"


@pytest.mark.parametrize("argv, expected", [
    (["--help"], ["replay three scripted questions through the proxy"]),
    (["demo", "--help"], [
        "Replay three scripted questions through the real proxy",
        "after question 3",
        "the upstreams are synthetic fixtures",
        "--scenario homelab replays redacted captures from a real cluster",
    ]),
])
def test_cli_help_describes_current_demo(argv, expected, capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(argv)
    assert excinfo.value.code == 0
    output = " ".join(capsys.readouterr().out.split())
    for text in expected:
        assert text in output


def test_homelab_cli_replays_capture_and_verifies_every_answer(tmp_path):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = main([
            "demo", "--scenario", "homelab", "--no-viewer", "--exit",
            "--evidence-root", str(tmp_path),
        ])
    assert code == 0
    text = output.getvalue()
    assert "DEMO OK" in text and "[FAIL]" not in text
    assert "Is PR #2 live, and where?" in text
    assert "reverted" in text
    assert "What is running in mcgp-demo and which commit/PR built it?" in text
    assert "Which Kargo freight is deployed, and which Argo CD application deploys it?" in text
    assert "nodes=41 edges=46" in text
    assert "PR #5" in text and SHA in text and FREIGHT in text
    directory, = tmp_path.iterdir()
    answers = directory / "answers.jsonl"
    records = [json.loads(line) for line in answers.read_text().splitlines()]
    assert len(records) == 7
    assert sum(r["found"] for r in records) == 6
    # The first answer is partial (PR #2 -> its merge commit, stopping at the
    # image tag that is not fetched); it exports and verifies like a found one.
    assert records[0]["found"] is False and records[0]["partial"] is True
    assert [node["type"] for node in records[0]["nodes"]] == ["PullRequest", "Commit"]
    assert records[0]["missing"]["type"] == "ImageTag"
    assert sum(bool(r["path_subgraph_file"]) for r in records) == 7
    expected = [
        ["PullRequest", "Commit"],
        ["Pod", "ImageTag", "Commit", "PullRequest"],
        ["Stage", "Freight"],
        ["Stage", "Application"],
        ["Application", "Pod"],
        ["Pod", "ImageTag", "Freight"],
    ]
    for record, types in zip(records[1:], expected, strict=True):
        assert [node["type"] for node in record["nodes"]] == types
        file = directory / record["path_subgraph_file"]
        assert hashlib.sha256(file.read_bytes()).hexdigest() == record["path_subgraph_sha256"]
    assert records[2]["nodes"][0]["key"] == POD
    assert records[2]["nodes"][-1]["key"] == "alterminder/mcgp-demo#5"
    assert records[3]["nodes"][-1]["key"] == FREIGHT
    assert verify_evidence(answers) == 0
    checked = json.loads((directory / "checked.json").read_text())
    assert sum(call["count"] for call in checked["tool_calls"]) == 17


def test_fixture_directory_switch_returns_exact_captured_payloads_and_rejects_unknown_reads():
    async def replay():
        transport = StdioTransport(
            command=sys.executable,
            args=["-m", "karto.stubs.fixtures", "github", "--fixture-dir", str(FIXTURES)],
        )
        async with Client(transport) as client:
            capture = json.loads((FIXTURES / "capture.json").read_text())
            for call in capture["calls"]:
                if not call["tool"].startswith("github_"):
                    continue
                result = await client.call_tool_mcp(call["tool"][7:], call["arguments"])
                expected = json.loads((FIXTURES / call["file"]).read_text())
                assert [block.model_dump(mode="json", by_alias=True, exclude_unset=True) for block in result.content] == expected["content"]
                assert result.structured_content == expected.get("structuredContent")
                assert result.is_error == expected.get("isError", False)
            for args in (
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 2},
                {"method": "get", "owner": "alterminder", "repo": "mcgp-demo", "pullNumber": 42},
            ):
                result = await client.call_tool_mcp("pull_request_read", args)
                assert result.is_error
    asyncio.run(replay())


TOKEN_SIGNATURE = re.compile(
    r"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}|"
    r"\bglsa_[A-Za-z0-9_]{20,}|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
    r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}|"
    r"(?i:bearer|basic)\s+[A-Za-z0-9+/_.=-]{8,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


PRIVATE_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))
INTERNAL_HOST = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:alter\.lab|svc(?:\.cluster\.local)?)(?![a-z0-9.-])",
    re.IGNORECASE,
)
EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_QUERY = re.compile(r"(?:https?://|/)[^\s\"'`<>]*\?[^\s\"'`<>]+", re.IGNORECASE)


def assert_capture_safe(value):
    if isinstance(value, dict):
        if str(value.get("kind", "")).lower() == "secret":
            # Mirror of demo.assert_export_safe: scalar resource references
            # (refused-request arguments) are metadata, not Secret contents.
            assert set(value) <= {"kind", "name", "namespace"} and all(
                isinstance(v, str) for v in value.values()
            ), "secret payload"
        assert not {"nodeName", "serviceAccount", "serviceAccountName"}.intersection(value), "workload identity"
        if "username" in value:
            assert value["username"] == "controller", "controller identity"
        for role in ("author", "committer"):
            person = value.get(role)
            if isinstance(person, dict) and "name" in person:
                assert person["name"] in {"alterminder", "GitHub"}, "human name"
        for item in value.values():
            assert_capture_safe(item)
    elif isinstance(value, list):
        for item in value:
            assert_capture_safe(item)
    elif isinstance(value, str):
        assert not TOKEN_SIGNATURE.search(value), "credential signature"
        for match in re.finditer(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])", value):
            address = ipaddress.ip_address(match.group())
            assert not any(address in network for network in PRIVATE_NETWORKS), "private IPv4"
        for match in INTERNAL_HOST.finditer(value):
            assert match.group().lower() == "registry.alter.lab", "internal hostname"
        for match in EMAIL.finditer(value):
            assert match.group().lower().endswith("@users.noreply.github.com") or match.group() == "author@example.invalid", "non-noreply email"
        assert not URL_QUERY.search(value), "URL query"
        for match in re.finditer(r"[A-Za-z0-9+_=-]{32,}", value):
            candidate = match.group()
            if re.fullmatch(
                r"kubernetes_pods_list_in_namespace|pods_get_(?:checkout|grafana-mcp|kubernetes-mcp)-[0-9a-f]+-[a-z0-9]+"
                # Fixed GitHub heading anchors used by the try-it path picker.
                r"|graph-scoped-gateway-access-issue-token-and-scope-check"
                r"|agentgateway-configuration-v170-sidecar",
                candidate,
            ):
                continue
            if re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", candidate):
                continue
            if re.fullmatch(r"[0-9a-fA-F-]{36}", candidate):
                continue
            entropy = -sum((n / len(candidate)) * math.log2(n / len(candidate)) for n in Counter(candidate).values())
            assert entropy < 3.5, "high-entropy non-identity string"
        try:
            embedded = yaml.safe_load(value)
        except yaml.YAMLError:
            return
        if isinstance(embedded, (dict, list)):
            assert_capture_safe(embedded)


def test_committed_homelab_fixtures_are_safe_to_publish():
    files = [file for file in FIXTURES.rglob("*") if file.is_file()]
    assert files
    for file in files:
        try:
            value = json.loads(file.read_text()) if file.suffix == ".json" else file.read_text()
            assert_capture_safe(value)
        except AssertionError as error:
            raise AssertionError(f"unsafe capture: {file.relative_to(ROOT)} ({error})") from None


@pytest.mark.parametrize("value", [
    "ghp_" + "a" * 36,
    "glsa_" + "b" * 32,
    "AKIA" + "X" * 16,
    "Bearer not-a-real-credential",
    "-----BEGIN PRIVATE KEY-----",
    "aZ7_kL2+nM9=pQ4-rS8_tU6+vW1=xY5-bC3",
    {"kind": "Secret", "data": {}},
    {"content": [{"text": "apiVersion: v1\nkind: Secret\ndata: {}\n"}]},
])
def test_capture_scan_detects_unsafe_values(value):
    with pytest.raises(AssertionError):
        assert_capture_safe(value)


@pytest.mark.parametrize("value, reason", [
    ("10.0.0.1", "private IPv4"),
    ("172.16.0.1", "private IPv4"),
    ("172.31.255.255", "private IPv4"),
    ("192.168.1.1", "private IPv4"),
    ({"content": [{"text": "hostIP: 10.1.2.3\n"}]}, "private IPv4"),
    ({"structuredContent": {"podIP": "192.168.0.1"}}, "private IPv4"),
    ("https://grafana.alter.lab", "internal hostname"),
    ("https://REGISTRY.ALTER.LAB.other.alter.lab", "internal hostname"),
    ("http://monitoring.svc.cluster.local", "internal hostname"),
    ("https://kubernetes.default.svc", "internal hostname"),
    ("noreply@github.com", "non-noreply email"),
    ("person@example.com", "non-noreply email"),
    ("person@users.noreply.github.com.invalid", "non-noreply email"),
    ({"commit": {"author": {"name": "Example Person"}}}, "human name"),
    ({"spec": {"nodeName": "example-node"}}, "workload identity"),
    ({"spec": {"serviceAccountName": "default"}}, "workload identity"),
    ({"spec": {"serviceAccount": "default"}}, "workload identity"),
    ({"initiatedBy": {"username": "example-controller"}}, "controller identity"),
    ("https://avatars.githubusercontent.com/u/1?v=4", "URL query"),
    ("/checkout?items=0.05", "URL query"),
])
def test_capture_scan_detects_publication_privacy_leaks(value, reason):
    with pytest.raises(AssertionError, match=reason):
        assert_capture_safe(value)


@pytest.mark.parametrize("value", [
    "127.0.0.1", "0.0.0.0", "172.15.255.255", "172.32.0.0", "8.8.8.8",
    "registry.alter.lab/mcgp-demo/checkout:" + SHA,
    "3813840+alterminder@users.noreply.github.com", "author@example.invalid",
    {"commit": {"author": {"name": "alterminder"}, "committer": {"name": "GitHub"}}},
    {"initiatedBy": {"username": "controller"}},
    "mcgp-demo/checkout-c5d468fff-bfz7l", SHA,
])
def test_capture_scan_preserves_approved_public_identities(value):
    assert_capture_safe(value)
