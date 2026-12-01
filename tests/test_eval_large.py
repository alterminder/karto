from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from fastmcp import Client
import yaml

ROOT = Path(__file__).resolve().parents[1]


def generate(path):
    result = subprocess.run([sys.executable, str(ROOT / "scripts/eval_generate.py"), "--out", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return path / "fixtures-large"


def payload(path):
    return yaml.safe_load(json.loads(path.read_text())["content"][0]["text"])


def test_large_world_is_deterministic_and_truth_distinguishes_traps(tmp_path):
    first = generate(tmp_path / "first")
    second = generate(tmp_path / "second")
    hashes = lambda root: {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*.json")}
    assert hashes(first.parent) == hashes(second.parent)
    pods = payload(first / "kubernetes/pods_list.json")
    commits = payload(first / "github/list_commits.json")
    prs = payload(first / "github/list_pull_requests.json")
    assert len(pods) == 300 and len(commits) == 100 and len(prs) == 30
    assert {p["metadata"]["namespace"] for p in pods} >= {"shop", "staging", "canary", "perf"}
    checkout = {p["metadata"]["namespace"]: p["spec"]["containers"][0]["image"].split(":")[-1] for p in pods if p["metadata"]["name"] == "checkout-7f9c"}
    assert checkout["shop"][:7] == checkout["staging"][:7] == checkout["canary"][:7]
    assert len(set(checkout.values())) == 4
    truth = json.loads((first.parent / "true_links_large.json").read_text())
    pairs = {frozenset(p) for p in truth["links"]}
    assert frozenset(["Pod:shop/checkout-7f9c", "PullRequest:101"]) in pairs
    assert frozenset(["Pod:staging/checkout-7f9c", "PullRequest:102"]) in pairs
    assert frozenset(["Pod:canary/checkout-7f9c", "PullRequest:101"]) not in pairs
    assert frozenset(["Stage:kargo/checkout-canary", "PullRequest:102"]) in pairs
    assert all("PullRequest:126" not in pair for pair in pairs)


def test_large_stubs_serve_namespace_point_reads_and_gitops(tmp_path):
    fixtures = generate(tmp_path)

    async def scenario():
        config = {"mcpServers": {"kubernetes": {"command": sys.executable, "args": ["-m", "karto.stubs.fixtures", "kubernetes", "--fixtures-dir", str(fixtures)]}}}
        async with Client(config) as client:
            pods = await client.call_tool("pods_list_in_namespace", {"namespace": "staging"})
            assert len(yaml.safe_load(pods.content[0].text)) == 75
            pod = await client.call_tool("pods_get", {"name": "checkout-7f9c", "namespace": "staging"})
            assert pod.structured_content["metadata"]["namespace"] == "staging"
            stages = await client.call_tool("resources_list", {"apiVersion": "kargo.akuity.io/v1alpha1", "kind": "Stage", "namespace": "kargo"})
            assert len(yaml.safe_load(stages.content[0].text)) == 4
            stage = await client.call_tool("resources_get", {"apiVersion": "kargo.akuity.io/v1alpha1", "kind": "Stage", "name": "checkout-canary", "namespace": "kargo"})
            assert stage.structured_content["status"]["freightSummary"] == "freight-checkout-canary"
            freights = await client.call_tool("resources_list", {"apiVersion": "kargo.akuity.io/v1alpha1", "kind": "Freight"})
            assert len(yaml.safe_load(freights.content[0].text)) == 4
            app = await client.call_tool("resources_get", {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application", "name": "checkout-canary", "namespace": "argocd"})
            assert app.structured_content["metadata"]["annotations"]["kargo.akuity.io/authorized-stage"] == "kargo:checkout-canary"
            missing = await client.call_tool("resources_list", {"apiVersion": "v1", "kind": "ConfigMap"})
            assert yaml.safe_load(missing.content[0].text) == []
            events = await client.call_tool("events_list", {"namespace": "shop"})
            assert events.content[0].text == "# No events found"
    asyncio.run(scenario())


def test_large_proxy_captures_complete_gitops_chain_without_truncation(tmp_path):
    from karto.config import build_runtime

    fixtures = generate(tmp_path)
    config = yaml.safe_load((ROOT / "eval/proxy-large.yaml").read_text())
    config["mappings"] = str(ROOT / "mappings")
    config["evidence_root"] = str(tmp_path / "evidence")
    for upstream in config["upstreams"].values():
        upstream["command"][-1] = str(fixtures)
    path = tmp_path / "proxy.yaml"
    path.write_text(yaml.safe_dump(config))
    runtime = build_runtime(path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool("kubernetes_pods_list", {})
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop", "perPage": 100})
            await client.call_tool("github_list_pull_requests", {"owner": "demo", "repo": "shop", "perPage": 100})
            for kind in ("Stage", "Freight"):
                await client.call_tool("kubernetes_resources_list", {"apiVersion": "kargo.akuity.io/v1alpha1", "kind": kind})
            result = await client.call_tool("graph_path", {"start": "Stage:kargo/checkout-canary", "end_type": "PullRequest"})
            answer = result.structured_content
            assert answer["found"] and not answer["truncated"]
            assert [(n["type"], n["key"]) for n in answer["nodes"]][-1] == (
                "PullRequest", "demo/shop#102"
            )
            assert [n["type"] for n in answer["nodes"]] == ["Stage", "Freight", "ImageTag", "Commit", "PullRequest"]
            assert all(edge["calls"] for edge in answer["edges"])
            assert "mermaid" in answer
            wrong_prefix = await client.call_tool("github_get_commit", {"owner": "demo", "repo": "shop", "sha": payload(fixtures / "github/list_commits.json")[0]["sha"][:7]})
            assert "ambiguous" in wrong_prefix.content[0].text
            missing = await client.call_tool("graph_path", {"start": "Pod:canary/checkout-7f9c", "end_type": "PullRequest"})
            assert not missing.structured_content["found"]
    try:
        asyncio.run(scenario())
    finally:
        runtime.close()
