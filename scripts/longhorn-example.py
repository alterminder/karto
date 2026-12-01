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
from karto.viewer import start_viewer, viewer_url

ROOT = Path(__file__).resolve().parents[1]
QUESTION = "Is the storage behind shop/payments-9a1b healthy?"
VOLUME_KEY = "longhorn-system/pvc-6b1f2d8e"


async def run(args):
    with tempfile.TemporaryDirectory(prefix="karto-longhorn-") as directory:
        config = Path(directory) / "proxy.yaml"
        config.write_text(yaml.safe_dump({"mappings": str(ROOT / "mappings"), "upstreams": {
            "kubernetes": {"prefix": "kubernetes", "command": [sys.executable, "-m", "karto.stubs.fixtures", "kubernetes"]}
        }}))
        runtime = build_runtime(config, evidence_root=args.evidence_root or user_evidence_root())
        viewer = None
        try:
            if args.viewer:
                viewer = start_viewer(runtime, host="127.0.0.1", port=args.port)
                if viewer is None:
                    raise RuntimeError("viewer could not bind its port")
                viewer.reader.attach_loop(asyncio.get_running_loop())
                print("Session viewer: " + viewer_url(*viewer.address), flush=True)
            async with Client(runtime.proxy) as client:
                # A single upstream's tools are exposed without the server
                # prefix (the proxy attributes them to the sole server).
                await client.call_tool("resources_get", {
                    "apiVersion": "longhorn.io/v1beta2", "kind": "Volume",
                    "namespace": "longhorn-system", "name": "pvc-6b1f2d8e",
                })
                await client.call_tool("pods_get", {"namespace": "shop", "name": "payments-9a1b"})
                print(QUESTION)
                answer = (await client.call_tool("graph_path", {
                    "start": "Volume:" + VOLUME_KEY,
                    "end": {"type": "Pod", "key": "shop/payments-9a1b"},
                    "question": QUESTION,
                })).data
                hops = [hop["type"] for hop in answer["edges"]]
                if not answer["found"] or hops != ["BACKS", "USED_BY"]:
                    raise RuntimeError("expected Volume -> PVC -> Pod joins were not found")
                print(answer["summary"])
                print(answer["mermaid"])
                print("Longhorn volume longhorn-system/pvc-6b1f2d8e: state attached, robustness degraded, "
                      "size 10Gi. Its Kubernetes status claims shop/payments-data, used by pod "
                      "payments-9a1b (workload payments/Deployment). Replay evidence, not current state.")
                print("Ledger directory: " + str(runtime.ledger.directory), flush=True)
                if args.viewer:
                    print("Press Ctrl+C to stop the viewer.", flush=True)
                    await asyncio.Event().wait()
        finally:
            if viewer:
                viewer.stop()
            runtime.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay a degraded Longhorn volume used by a pod without a cluster")
    parser.add_argument("--viewer", action="store_true")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--evidence-root", type=Path)
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        pass
