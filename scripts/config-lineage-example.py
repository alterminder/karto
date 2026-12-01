"""Config-change lineage without a cluster: "what changed in config before the OOM?"

A read-only scripted run against the bundled replay fixtures (no model, no
API key). The Argo CD Application's sync revision is followed into the config
repository (``Application -> Commit -> PullRequest``): the config change a
person should look at first. The last graph_path call also shows that the old
short commit key still resolves to its repository-qualified identity.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

import yaml
from fastmcp import Client

from karto.config import build_runtime
from karto.resources import user_evidence_root

ROOT = Path(__file__).resolve().parents[1]
QUESTION = "What changed in config before the OOM?"
CONFIG_SHA = "b291db73e00a2d3d87993faf0a899d1f254ae390"


async def run(args):
    with tempfile.TemporaryDirectory(prefix="karto-config-") as directory:
        config = Path(directory) / "proxy.yaml"
        config.write_text(
            yaml.safe_dump(
                {
                    "mappings": str(ROOT / "mappings"),
                    "repositories": [
                        {"name": "alterminder/mcgp-demo", "role": "app"},
                        {"name": "alterminder/homelab", "role": "config"},
                    ],
                    "upstreams": {
                        name: {
                            "prefix": name,
                            "command": [
                                sys.executable,
                                "-m",
                                "karto.stubs.fixtures",
                                name,
                            ],
                        }
                        for name in ("github", "kubernetes")
                    },
                }
            ),
            encoding="utf-8",
        )
        runtime = build_runtime(
            config, evidence_root=args.evidence_root or user_evidence_root()
        )
        try:
            async with Client(runtime.proxy) as client:
                # 1. The GitOps state: the Application and what it synced.
                await client.call_tool(
                    "kubernetes_resources_get",
                    {
                        "apiVersion": "argoproj.io/v1alpha1",
                        "kind": "Application",
                        "name": "mcgp-demo",
                        "namespace": "argocd",
                    },
                )
                # 2. The config repository's commit at that sync revision.
                await client.call_tool(
                    "github_get_commit",
                    {"owner": "alterminder", "repo": "homelab", "sha": CONFIG_SHA},
                )
                # 3. The pull request that carried the change.
                await client.call_tool(
                    "github_pull_request_read",
                    {
                        "method": "get",
                        "owner": "alterminder",
                        "repo": "homelab",
                        "pullNumber": 17,
                    },
                )
                print(QUESTION)
                answer = (
                    await client.call_tool(
                        "graph_path",
                        {
                            "start": "Application:argocd/mcgp-demo",
                            "end_type": "PullRequest",
                            "question": QUESTION,
                        },
                    )
                ).data
                if not answer["found"]:
                    raise RuntimeError("the config lineage path was not found")
                print(answer["summary"])
                print(answer["mermaid"])
                pr = answer["nodes"][-1]
                print(
                    f"Config change before the OOM: {pr['key']} — "
                    f"{pr['props'].get('title')} (merged {pr.get('time')})."
                )
                print(
                    "A linked path, not a proven cause: the OOM needs its own "
                    "evidence (events, limits). Nothing was written."
                )
                # The old short key resolves to the qualified identity.
                short = (
                    await client.call_tool(
                        "graph_path",
                        {
                            "start": "Commit:" + CONFIG_SHA,
                            "end_type": "PullRequest",
                            "question": QUESTION,
                        },
                    )
                ).data
                if not short["found"] or short["nodes"][0]["key"] != (
                    "alterminder/homelab@" + CONFIG_SHA
                ):
                    raise RuntimeError("the short commit key did not resolve")
                print(
                    "Old short key Commit:"
                    + CONFIG_SHA
                    + " resolved to "
                    + short["nodes"][0]["key"]
                    + "."
                )
                print("Ledger directory: " + str(runtime.ledger.directory))
        finally:
            runtime.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Config-change lineage (Application -> Commit -> PullRequest) from the replay fixtures"
    )
    parser.add_argument("--evidence-root", type=Path)
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        pass
