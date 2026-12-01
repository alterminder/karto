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
QUESTION = "Is shop/payments-9a1b memory climbing toward its limit?"
METRIC = "container_memory_working_set_bytes"
KEY = "shop/payments-9a1b/" + METRIC
CLIMB = [("2026-11-15T10:02:00Z", "384Mi"), ("2026-11-15T10:04:00Z", "452Mi"), ("2026-11-15T10:06:00Z", "505Mi")]


async def run(args):
    with tempfile.TemporaryDirectory(prefix="karto-metrics-") as directory:
        config = Path(directory) / "proxy.yaml"
        config.write_text(yaml.safe_dump({"mappings": str(ROOT / "mappings"), "upstreams": {
            name: {"prefix": name, "command": [sys.executable, "-m", "karto.stubs.fixtures", name]}
            for name in ("grafana", "kubernetes")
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
                # A bounded Prometheus instant query per evaluation instant:
                # three dated memory observations on the payments pod.
                for at, _ in CLIMB:
                    await client.call_tool("grafana_query_prometheus", {
                        "datasourceUid": "prometheus",
                        "expr": f'{METRIC}{{namespace="shop",pod="payments-9a1b"}}',
                        "queryType": "instant", "endTime": at,
                    })
                # pods_top is the same shape of observation from the metrics
                # server; its result carries no timestamp, so the sample has
                # no source time (the card says "sampled at call time") and
                # the call time is kept only as observed_at.
                await client.call_tool("kubernetes_pods_top", {"namespace": "shop"})
                await client.call_tool("kubernetes_pods_get", {"namespace": "shop", "name": "payments-9a1b"})
                print(QUESTION)
                answer = (await client.call_tool("graph_path", {
                    "start": "Metric:" + KEY + "/" + CLIMB[-1][0],
                    "end": {"type": "Pod", "key": "shop/payments-9a1b"},
                    "question": QUESTION,
                })).data
                if not answer["found"] or answer["edges"][0]["type"] != "OBSERVED_ON":
                    raise RuntimeError("expected Metric -> Pod observation join was not found")
                print(answer["summary"])
                print(answer["mermaid"])
                for at, value in CLIMB:
                    print(f"  {at}  working set {value} (limit 512Mi)")
                print("Memory climbed 384Mi -> 452Mi -> 505Mi against a 512Mi limit; the pod's last "
                      "termination was OOMKilled (exit 137) at 10:06. Replay evidence, not current state.")
                print("Ledger directory: " + str(runtime.ledger.directory), flush=True)
                if args.viewer:
                    print("Press Ctrl+C to stop the viewer.", flush=True)
                    await asyncio.Event().wait()
        finally:
            if viewer:
                viewer.stop()
            runtime.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay a memory climb before OOM on the payments pod without a cluster")
    parser.add_argument("--viewer", action="store_true")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--evidence-root", type=Path)
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        pass
