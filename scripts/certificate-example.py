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
from karto.snapshot import session_snapshot
from karto.viewer import start_viewer, viewer_url

ROOT = Path(__file__).resolve().parents[1]
QUESTION = "When does the payments TLS certificate expire?"
CERT_KEY = "shop/payments-tls"


async def run(args):
    with tempfile.TemporaryDirectory(prefix="karto-cert-") as directory:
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
                    "apiVersion": "cert-manager.io/v1", "kind": "Certificate",
                    "namespace": "shop", "name": "payments-tls",
                })
                print(QUESTION)
                answer = (await client.call_tool("graph_path", {
                    "start": "Certificate:" + CERT_KEY,
                    "end": {"type": "Pod", "key": "shop/payments-9a1b"},
                    "question": QUESTION,
                })).data
                nodes = {n["labels"][0]: n for n in session_snapshot(runtime)["nodes"]}
                cert = nodes.get("Certificate")
                if cert is None or cert["props"]["key"] != CERT_KEY:
                    raise RuntimeError("the Certificate was not mapped")
                props = cert["props"]
                if props["secret_name"] != "payments-tls" or props["ready"] != "True":
                    raise RuntimeError("the Certificate lost its secretName or Ready condition")
                print(f"Certificate {props['key']}: secretName {props['secret_name']} "
                      f"(the Secret itself is never fetched), expires {props['not_after']}, "
                      f"renews {props['renewal_time']}, Ready {props['ready']} reason {props['ready_reason']}.")
                print("DNS names: " + ", ".join(props["dns_names"]))
                print(answer["summary"])
                if answer["found"] or any(t in nodes for t in ("Ingress", "Gateway")):
                    raise RuntimeError("no Ingress or Gateway is mapped here; the join must not be invented")
                print("No Ingress or Gateway was fetched in this replay, so nothing is joined or invented. "
                      "Replay evidence, not current state.")
                print("Ledger directory: " + str(runtime.ledger.directory), flush=True)
                if args.viewer:
                    print("Press Ctrl+C to stop the viewer.", flush=True)
                    await asyncio.Event().wait()
        finally:
            if viewer:
                viewer.stop()
            runtime.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay an expiring cert-manager Certificate without a cluster")
    parser.add_argument("--viewer", action="store_true")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--evidence-root", type=Path)
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        pass
