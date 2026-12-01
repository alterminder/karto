from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from fastmcp import Client

from .config import ProxyRuntime, RepositoryEntry, Upstream, load_settings
from .demo import Demo
from .resources import replay_fixtures_dir

Q1 = "Is PR #2 live, and where?"
Q2 = "What is running in mcgp-demo and which commit/PR built it?"
Q3 = "Which Kargo freight is deployed, and which Argo CD application deploys it?"


class HomelabDemo(Demo):
    def __init__(self, config, evidence_root, *, step_delay=0.0, fixer=False, fixer_binary=None):
        fixtures = replay_fixtures_dir() / "homelab"
        self.capture = json.loads((fixtures / "capture.json").read_text())
        settings = load_settings(config)
        self._fixer_tmp: tempfile.TemporaryDirectory[str] | None = None
        self.fixer_restart_log: Path | None = None
        restart_args: tuple[str, ...] = ()
        if fixer:
            self._fixer_tmp = tempfile.TemporaryDirectory(prefix="karto-demo-restarts-")
            self.fixer_restart_log = Path(self._fixer_tmp.name) / "restarts.jsonl"
            restart_args = ("--restart-log", str(self.fixer_restart_log))
        upstreams = tuple(
            Upstream(
                name=server, prefix=server, url=None, env=(),
                command=(
                    sys.executable,
                    "-m",
                    "karto.stubs.fixtures",
                    server,
                    "--fixture-dir",
                    str(fixtures.resolve()),
                    *(restart_args if server in ("kubernetes", "grafana") else ()),
                ),
            )
            for server in ("github", "kubernetes", "grafana")
        )
        self.runtime = ProxyRuntime(replace(
            settings, upstreams=upstreams,
            repositories=(RepositoryEntry(self.capture["repository"].lower(), "app"),),
            evidence_root=Path(evidence_root).resolve() if evidence_root is not None else settings.evidence_root,
        ))
        self.failures = []
        self.steps = []
        self.step_delay = step_delay
        self.fixer = fixer
        self.fixer_binary = fixer_binary

    def fixer_path_args(self):
        return {
            "start": "Pod:mcgp-demo/" + self.capture["checkout_pod"],
            "end_type": "PullRequest",
            "question": Q2,
        }

    def fixer_out_of_scope_pod(self, namespace, approved_pod):
        return "other-pod"

    async def scenario(self):
        capture = self.capture
        # Repository-qualified keys (config-lineage design): the capture's
        # GitHub calls name this repository in their owner/repo arguments.
        repo = capture["repository"].lower()
        pod_key = "mcgp-demo/" + capture["checkout_pod"]
        freight_key = "mcgp/" + capture["freight"]
        sha = capture["deployed_sha"]
        print(f"Homelab capture: {capture['captured_at']} — {capture['repository']}")
        print("Frozen, redacted live reads; no live upstream is contacted.")
        async with Client(self.runtime.proxy) as client:
            for call in capture["calls"]:
                await self.call(client, call["tool"], call["arguments"])
                self.report("after " + call["file"])
                await self.pause()
            self.check("captured graph counts", self.counts() == (41, 46), str(self.counts()))

            print("\nQuestion 1: " + Q1)
            answer = await self.path(client, start="PullRequest:2", end_type="Pod", question=Q1)
            self.check("PR #2 has no path to a captured Pod", not answer["found"], answer["summary"])
            answer = await self.path(client, start="PullRequest:2", end_type="Commit", question=Q1)
            self.check(
                "PR #2 links only to its historical merge commit",
                answer["found"] and [n["type"] for n in answer["nodes"]] == ["PullRequest", "Commit"]
                and answer["nodes"][-1]["key"] == repo + "@1ffd6f8d2c785299abc382ed4c0cf8d59bc8b75c",
                answer["summary"],
            )
            print("  PR #2 was reverted by PR #3, according to the captured revert title and commit text.")
            print("  The graph has merge evidence, but no PR #2 -> Pod deployment path in these reads.")
            print("  There is no REVERTS edge; no path is not proof about workloads outside this capture.")
            self.record_step(Q1)

            print("\nQuestion 2: " + Q2)
            rows = self.runtime.graph.db.execute(
                "MATCH (p:Pod)-[:RUNS_IMAGE]->(i:ImageTag) "
                "RETURN p.key AS pod, p.state AS state, i.key AS image_tag ORDER BY p.key"
            ).fetchall()
            for row in rows:
                print(f"  {row['pod']}: first-container state={row['state']}, image tag={row['image_tag']}")
            answer = await self.path(client, start="Pod:" + pod_key, end_type="PullRequest", question=Q2)
            self.check(
                "checkout lineage: Pod -> ImageTag -> Commit -> PullRequest",
                answer["found"] and [n["type"] for n in answer["nodes"]] == ["Pod", "ImageTag", "Commit", "PullRequest"]
                and answer["nodes"][1]["key"] == "registry.alter.lab/mcgp-demo/checkout:" + sha
                and answer["nodes"][2]["key"] == repo + "@" + sha
                and answer["nodes"][-1]["key"] == repo + "#5",
                answer["summary"],
            )
            print(f"  checkout is running {sha}, built from merged PR #5 (AMD64 repair).")
            print("  Grafana/Kubernetes MCP infrastructure images have no build lineage in the captured application repository.")
            print("  CheckoutHigh5xx was Normal; events_list returned no recent Events. No failure is invented.")
            self.record_step(Q2)

            print("\nQuestion 3: " + Q3)
            for start, end, types in (
                ("Stage:mcgp/checkout", "Freight:" + freight_key, ["Stage", "Freight"]),
                ("Stage:mcgp/checkout", "Application:argocd/mcgp-demo", ["Stage", "Application"]),
                ("Application:argocd/mcgp-demo", "Pod:" + pod_key, ["Application", "Pod"]),
                ("Pod:" + pod_key, "Freight:" + freight_key, ["Pod", "ImageTag", "Freight"]),
            ):
                end_type, end_key = end.split(":", 1)
                answer = await self.path(client, start=start, end={"type": end_type, "key": end_key}, question=Q3)
                self.check(" -> ".join(types), answer["found"] and [n["type"] for n in answer["nodes"]] == types, answer["summary"])
            print(f"  Stage mcgp/checkout has current Freight {freight_key} (image {sha}).")
            print("  Its authorized Application argocd/mcgp-demo deploys the mcgp-demo namespace: Synced / Healthy at capture time.")
            print("  These are deploy-state and merge-message links, not proof of cause or current live state.")
            self.record_step(Q3)
