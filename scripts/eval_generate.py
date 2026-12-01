#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

SEED = 172026
NAMESPACES = ("shop", "staging", "canary", "perf")
SERVICES = ("checkout", "cart", "payments", "catalog", "inventory", "shipping", "auth", "search")


def digest(value: str) -> str:
    return hashlib.sha1(f"{SEED}:{value}".encode()).hexdigest()


def timestamp(minutes: int) -> str:
    return (datetime(2026, 11, 17, 8, tzinfo=timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def metadata(namespace: str, name: str, minutes: int = 120) -> dict:
    return {"namespace": namespace, "name": name, "uid": digest(f"{namespace}/{name}"), "creationTimestamp": timestamp(minutes)}


def envelope(value, structured=None) -> dict:
    result = {"content": [{"type": "text", "text": json.dumps(value, indent=2) + "\n"}]}
    if structured is not None:
        result["structuredContent"] = structured
    return result


def pod_table(pods: list[dict]) -> dict:
    return {"columns": ["Name", "Namespace", "Status", "Age", "Labels", "apiVersion", "kind"], "items": [
        {"Name": p["metadata"]["name"], "Namespace": p["metadata"]["namespace"], "Status": "Running", "Age": "5m", "Labels": "app=" + p["metadata"]["labels"]["app"], "apiVersion": "v1", "kind": "Pod"} for p in pods]}


def generate(out: Path) -> dict:
    rng = random.Random(SEED)
    tags = [digest(f"commit:{i}") for i in range(100)]
    for a, b in ((0, 1), (2, 3), (4, 5)):
        tags[b] = tags[a][:7] + tags[b][7:]
    absent = tags[0][:7] + digest("absent-checkout")[7:]
    cart_absent = digest("absent-cart")
    prs, commits, pods, alerts, stages, freights, apps = [], [], [], [], [], [], []
    nodes, direct = set(), set()

    def node(kind, key):
        value = f"{kind}:{key}"
        nodes.add(value)
        return value

    def link(a, b):
        direct.add(tuple(sorted((a, b))))

    for i in range(30):
        number, service = 101 + i, SERVICES[i % len(SERVICES)]
        merged = i < 20
        prs.append({"number": number, "title": f"{service}: tune retry timeout", "body": "Adjust service retry thresholds.", "state": "closed" if i < 25 else "open", "draft": i >= 25, "merged": merged, "merged_at": timestamp(i * 2) if merged else None,
                    "head": {"ref": f"{service}/retry-{i}", "sha": digest(f"head:{i}"), "repo": {"full_name": "demo/shop"}}, "base": {"ref": "main", "sha": digest("base"), "repo": {"full_name": "demo/shop"}}, "created_at": timestamp(0), "updated_at": timestamp(i * 2)})
        node("PullRequest", number)
    for i, sha in enumerate(tags):
        service = SERVICES[i % len(SERVICES)]
        message = f"{service}: tune retry timeout" + (f" (#{101 + i})" if i < 30 else f" iteration {i}")
        commits.append({"sha": sha, "commit": {"message": message, "author": {"name": "Replay Engineer", "email": "replay@example.invalid", "date": timestamp(i * 2)}, "committer": {"name": "Replay CI", "email": "ci@example.invalid", "date": timestamp(i * 2)}}})
        commit_node = node("Commit", sha)
        if i < 20:
            link(commit_node, node("PullRequest", 101 + i))
    for namespace in NAMESPACES:
        for i in range(75):
            service = SERVICES[i % len(SERVICES)]
            name = ("checkout-7f9c", "cart-5d8b", "payments-9a1b", "catalog-6c7d")[i] if i < 4 else f"{service}-{i:04x}"
            tag = tags[rng.randrange(30, 90)]
            if i == 0:
                tag = {"shop": tags[0], "staging": tags[1], "canary": absent, "perf": tags[2]}[namespace]
            elif i == 1 and namespace == "shop":
                tag = cart_absent
            elif i == 2 and namespace == "canary":
                tag = tags[25]
            elif i == 3 and namespace == "shop":
                tag = tags[21]
            meta = metadata(namespace, name)
            meta["labels"] = {"app": service, "team": "commerce", "pod-template-hash": name.rsplit("-", 1)[1]}
            pods.append({"apiVersion": "v1", "kind": "Pod", "metadata": meta, "spec": {"containers": [{"name": service, "image": f"ghcr.io/demo/shop-{service}:{tag}", "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}}}], "nodeName": f"worker-{rng.randrange(1, 9)}"}, "status": {"phase": "Running", "startTime": timestamp(120 + NAMESPACES.index(namespace))}})
            link(node("Pod", f"{namespace}/{name}"), node("ImageTag", tag))
    image_tags = {p["spec"]["containers"][0]["image"].rsplit(":", 1)[1] for p in pods}
    for tag in image_tags & set(tags):
        link(node("ImageTag", tag), node("Commit", tag))
    for title, uid, namespace, pod in (
        ("CheckoutHigh5xx", "checkout-shop", "shop", "checkout-7f9c"),
        ("CheckoutHigh5xx", "checkout-staging", "staging", "checkout-7f9c"),
        ("CheckoutHigh5xx", "checkout-canary", "canary", "checkout-7f9c"),
        ("PaymentsLatency", "payments-perf", "perf", "payments-9a1b"),
        ("CartHigh5xx", "cart-shop", "shop", "cart-5d8b"),
        ("OrphanCheckoutHigh5xx", "checkout-orphan", "monitoring", "checkout-7f9c"),
        ("PrometheusConfigReloadFailed", "prometheus-config", "monitoring", "prometheus-0"),
        ("StorageLatency", "storage-latency", "storage", "longhorn-0"),
    ):
        labels = {"alertname": title, "namespace": namespace, "pod": pod, "severity": "critical"}
        alerts.append({"uid": uid, "title": title, "folder_uid": namespace + "-alerts", "rule_group": "commerce", "state": "firing", "health": "ok", "type": "alerting", "for": "0s", "last_evaluation": timestamp(130), "labels": {"team": "commerce"}, "annotations": {"summary": title + " is firing"}, "alerts": [{"labels": labels, "annotations": {"summary": title + " is firing"}, "state": "firing", "activeAt": timestamp(125), "value": "0.42"}]})
        alert_node = node("Alert", f"{title}/{namespace}/{pod}")
        if any(p["metadata"]["namespace"] == namespace and p["metadata"]["name"] == pod for p in pods):
            link(alert_node, node("Pod", f"{namespace}/{pod}"))
    for name, tag in (("checkout-canary", tags[1]), ("checkout-shop", tags[0]), ("payments-perf", tags[2]), ("cart-preview", cart_absent)):
        freight_name = "freight-" + name
        freights.append({"apiVersion": "kargo.akuity.io/v1alpha1", "kind": "Freight", "metadata": metadata("kargo", freight_name), "images": [{"tag": tag, "repoURL": "ghcr.io/demo/shop-checkout", "digest": "sha256:" + hashlib.sha256(tag.encode()).hexdigest()}], "origin": {"kind": "Warehouse", "name": name}})
        stages.append({"apiVersion": "kargo.akuity.io/v1alpha1", "kind": "Stage", "metadata": metadata("kargo", name), "status": {"freightSummary": freight_name, "health": {"status": "Healthy"}, "lastPromotion": {"name": "old-failed-" + name, "phase": "Failed"}}})
        app_meta = metadata("argocd", name)
        app_meta["annotations"] = {"kargo.akuity.io/authorized-stage": "kargo:" + name}
        apps.append({"apiVersion": "argoproj.io/v1alpha1", "kind": "Application", "metadata": app_meta, "spec": {"destination": {"namespace": "delivery-" + name}}, "status": {"sync": {"status": "Synced", "revision": digest("homelab-revision")}, "health": {"status": "Healthy"}}})
        link(node("Freight", "kargo/" + freight_name), node("ImageTag", tag))
        link(node("Stage", "kargo/" + name), node("Freight", "kargo/" + freight_name))
        link(node("Stage", "kargo/" + name), node("Application", "argocd/" + name))
    adjacency = {n: set() for n in nodes}
    for a, b in direct:
        adjacency[a].add(b)
        adjacency[b].add(a)
    unseen, supported = set(nodes), set()
    while unseen:
        start = min(unseen)
        component, pending = {start}, [start]
        while pending:
            for neighbour in adjacency[pending.pop()] - component:
                component.add(neighbour)
                pending.append(neighbour)
        unseen -= component
        supported.update(itertools.combinations(sorted(component), 2))
    truth = {"seed": SEED, "method": "Generator world assignments; exact SHA, merged PR number, namespace/pod, current freight and authorized stage. Links are undirected component closure, not causal or typed edges.", "nodes": sorted(nodes), "direct_links": [list(p) for p in sorted(direct)], "links": [list(p) for p in sorted(supported)]}
    fixtures = out / "fixtures-large"

    def write(relative, value):
        path = fixtures / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2) + "\n")

    write("github/list_commits.json", envelope(commits))
    write("github/list_pull_requests.json", envelope(prs))
    write("kubernetes/pods_list.json", envelope(pods, pod_table(pods)))
    for kind, rows in (("freights", freights), ("stages", stages), ("applications", apps)):
        write(f"kubernetes/resources_list_{kind}.json", envelope(rows, {"items": rows}))
    summaries = [{k: a[k] for k in ("uid", "title", "folder_uid", "rule_group", "state", "health", "labels", "annotations", "last_evaluation")} for a in alerts]
    write("grafana/alerting_rules_read_list.json", envelope(summaries))
    for alert in alerts:
        write("grafana/alerting_rules_read_" + alert["uid"] + ".json", envelope(alert))
    out.mkdir(parents=True, exist_ok=True)
    (out / "true_links_large.json").write_text(json.dumps(truth, indent=2) + "\n")
    return truth


def main():
    parser = argparse.ArgumentParser(description="Generate the seeded large replay fixtures and independent linkage truth using only the standard library.")
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "eval")
    args = parser.parse_args()
    truth = generate(args.out)
    print(f"Seed {SEED}; {len(truth['nodes'])} nodes, {len(truth['direct_links'])} direct links, {len(truth['links'])} supported pairs")


if __name__ == "__main__":
    main()
