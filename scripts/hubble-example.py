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
FLOW_KEY = "shop/checkout-7f9c/shop/payments-9a1b/8080/DROPPED/POLICY_DENIED"
QUESTION = "Is a Cilium policy blocking checkout to payments?"


async def run(args):
    with tempfile.TemporaryDirectory(prefix="karto-hubble-") as directory:
        config = Path(directory) / "proxy.yaml"
        config.write_text(yaml.safe_dump({"mappings": str(ROOT / "mappings"), "upstreams": {
            name: {"prefix": name, "command": [sys.executable, "-m", "karto.stubs.fixtures", name]}
            for name in ("hubble", "kubernetes")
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
                await client.call_tool("hubble_flows_summary", {"namespace": "shop", "pod": "checkout-7f9c", "to_pod": "payments-9a1b", "verdict": "DROPPED"})
                for name in ("checkout-7f9c", "payments-9a1b"):
                    await client.call_tool("kubernetes_pods_get", {"namespace": "shop", "name": name})
                print(QUESTION)
                for name, edge in (("checkout-7f9c", "FROM_POD"), ("payments-9a1b", "TO_POD")):
                    answer = (await client.call_tool("graph_path", {"start": "Flow:" + FLOW_KEY, "end": {"type": "Pod", "key": "shop/" + name}, "question": QUESTION})).data
                    if not answer["found"] or answer["edges"][0]["type"] != edge:
                        raise RuntimeError("expected Flow endpoint join was not found")
                    print(answer["summary"])
                    print(answer["mermaid"])
                await client.call_tool("kubernetes_resources_get", {"apiVersion": "cilium.io/v2", "kind": "CiliumNetworkPolicy", "namespace": "shop", "name": "deny-payments"})
                answer = (await client.call_tool("graph_path", {"start": "Flow:" + FLOW_KEY, "end": {"type": "Policy", "key": "shop/deny-payments"}, "question": QUESTION})).data
                if not answer["found"] or answer["edges"][0]["type"] != "DENIED_BY":
                    raise RuntimeError("expected Flow policy join was not found")
                print(answer["summary"])
                print(answer["mermaid"])
                print("3 observed DROPPED flows, POLICY_DENIED, reported policy shop/deny-payments; last seen 10:12. Replay evidence, not current state.")
                print("Ledger directory: " + str(runtime.ledger.directory), flush=True)
                if args.viewer:
                    print("Press Ctrl+C to stop the viewer.", flush=True)
                    await asyncio.Event().wait()
        finally:
            if viewer:
                viewer.stop()
            runtime.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay checkout-to-payments Cilium policy drops without a cluster")
    parser.add_argument("--viewer", action="store_true")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--evidence-root", type=Path)
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        pass
