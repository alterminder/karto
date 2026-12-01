"""Roadmap observations in the graph: Metric (pods_top and Prometheus instant
series), cert-manager Certificate and Longhorn Volume -> PVC -> Pod.

Also covers the mapper pieces they need: the reserved ["@called_at"] record
field, the pod_top_rows/longhorn_volume_rows melts, the timestamp transforms,
and declared types shared across mapping files.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from karto.fix_scope import ROLES
from karto.graph import SessionGraph
from karto.graph_tools import GraphPathTool
from karto.mapper import Mapper, load_mappings, parse_payload
from karto.redact import redact

ROOT = Path(__file__).resolve().parents[1]
MAPPINGS = load_mappings(ROOT / "mappings")
CALLED_AT = "2026-11-15T10:06:12Z"

PODS_TOP = {
    "columns": ["Namespace", "Name", "CPU", "Memory"],
    "items": [{"Namespace": "shop", "Name": "payments-9a1b", "CPU": "12m", "Memory": "505Mi"}],
}


def _props(graph, label, key):
    row = graph.db.execute(
        "MATCH (n:%s {key: $key}) RETURN properties(n) AS p" % label, {"key": key}
    ).fetchone()
    assert row is not None, (label, key)
    return row["p"]


def _prom(value, *, name="container_memory_working_set_bytes", labels=None):
    metric = {"namespace": "shop", "pod": "payments-9a1b"}
    if name is not None:
        metric["__name__"] = name
    metric.update(labels or {})
    return {"data": [{"metric": metric, "value": value}]}


def test_pods_top_rows_map_one_metric_observation_per_pod_and_metric():
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        result = mapper.map_call("kubernetes", "pods_top", PODS_TOP, call_id="top", called_at=CALLED_AT)
        assert result.nodes == [
            ("Metric", "shop/payments-9a1b/cpu/2026-11-15T10:06:00Z"),
            ("Metric", "shop/payments-9a1b/memory/2026-11-15T10:06:00Z"),
        ]
        cpu = _props(graph, "Metric", "shop/payments-9a1b/cpu/2026-11-15T10:06:00Z")
        memory = _props(graph, "Metric", "shop/payments-9a1b/memory/2026-11-15T10:06:00Z")
        assert cpu["value"] == "12m" and cpu["unit"] == "cores" and cpu["metric"] == "cpu"
        assert memory["value"] == "505Mi" and memory["unit"] == "bytes"
        # pods_top carries no upstream timestamp: the call time is kept as the
        # separately labelled observed_at and never becomes a source time.
        assert "time" not in cpu and "time_meaning" not in cpu
        assert cpu["observed_at"] == "2026-11-15T10:06:12Z"
        mapper.map_call("kubernetes", "pods_get", {"metadata": {"namespace": "shop", "name": "payments-9a1b"}},
                        call_id="pod", called_at=CALLED_AT)
        tool = GraphPathTool(graph, mapper)
        path = tool(start="Metric:shop/payments-9a1b/memory/2026-11-15T10:06:00Z",
                    end="Pod:shop/payments-9a1b")
        assert path["found"] and [hop["type"] for hop in path["edges"]] == ["OBSERVED_ON"]


def test_two_calls_in_one_minute_bucket_merge_and_different_buckets_do_not():
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        mapper.map_call("kubernetes", "pods_top", PODS_TOP, call_id="a", called_at="2026-11-15T10:06:01Z")
        mapper.map_call("kubernetes", "pods_top", {"columns": PODS_TOP["columns"],
                        "items": [{**PODS_TOP["items"][0], "Memory": "508Mi"}]},
                        call_id="b", called_at="2026-11-15T10:06:59Z")
        mapper.map_call("kubernetes", "pods_top", PODS_TOP, call_id="c", called_at="2026-11-15T10:07:01Z")
        keys = graph.node_keys("Metric")
        memory = sorted(key for key in keys if "/memory/" in key)
        assert memory == ["shop/payments-9a1b/memory/2026-11-15T10:06:00Z",
                          "shop/payments-9a1b/memory/2026-11-15T10:07:00Z"]
        # The later call in the same bucket upserts: one node, last value.
        assert _props(graph, "Metric", memory[0])["value"] == "508Mi"


def test_prometheus_instant_samples_map_dated_by_the_sample_time():
    payload = _prom([1794737160.0, "529530880"])  # 2026-11-15T10:06:00Z
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        mapper.map_call("grafana", "query_prometheus", payload, call_id="q", called_at=CALLED_AT)
        props = _props(graph, "Metric", "shop/payments-9a1b/container_memory_working_set_bytes/2026-11-15T10:06:00Z")
        assert props["value"] == "529530880" and props["unit"] == "bytes"
        assert props["time"] == "2026-11-15T10:06:00Z" and props["metric"] == "container_memory_working_set_bytes"


@pytest.mark.parametrize("payload", [
    # A free-form series without namespace+pod labels never maps.
    {"data": [{"metric": {"__name__": "go_goroutines", "job": "api"}, "value": [1794737160.0, "5"]}]},
    # An aggregated series has no __name__ (and its key cannot form).
    {"data": [{"metric": {"namespace": "shop", "pod": "payments-9a1b"}, "value": [1794737160.0, "1"]}]},
    # Only the bounded container series map; other names with the labels do not.
    _prom([1794737160.0, "5"], name="go_goroutines"),
    _prom([1794737160.0, "5"], name=None),
    # Range (matrix) results and scalars are not the bounded instant shape.
    {"data": [{"metric": {"__name__": "container_memory_working_set_bytes", "namespace": "shop", "pod": "payments-9a1b"},
               "values": [[1794737160.0, "1"]]}]},
    {"data": [1794737160.0, "42"]},
])
def test_unbounded_prometheus_shapes_never_map(payload):
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        mapper.map_call("grafana", "query_prometheus", payload, call_id="q", called_at=CALLED_AT)
        assert graph.node_keys("Metric") == []


def test_cpu_series_maps_with_its_seconds_unit():
    payload = _prom([1794737160.0, "1234.5"], name="container_cpu_usage_seconds_total")
    with SessionGraph() as graph:
        Mapper(graph, MAPPINGS).map_call("grafana", "query_prometheus", payload, call_id="q", called_at=CALLED_AT)
        props = _props(graph, "Metric", "shop/payments-9a1b/container_cpu_usage_seconds_total/2026-11-15T10:06:00Z")
        assert props["unit"] == "seconds"


def test_pod_top_and_prometheus_names_survive_redaction():
    payload = redact(parse_payload(json.dumps(_prom([1794737160.0, "1"]))))
    assert payload["data"][0]["metric"]["__name__"] == "container_memory_working_set_bytes"


CERTIFICATE = {
    "apiVersion": "cert-manager.io/v1",
    "kind": "Certificate",
    "metadata": {"namespace": "shop", "name": "payments-tls", "uid": "c1"},
    "spec": {"secretName": "payments-tls", "dnsNames": ["payments.demo", "www.payments.demo"]},
    "status": {
        "notAfter": "2026-11-22T10:00:00Z",
        "renewalTime": "2026-11-21T10:00:00Z",
        "conditions": [
            {"type": "Issuing", "status": "False", "reason": "Issued"},
            {"type": "Ready", "status": "True", "reason": "CertIssued"},
        ],
    },
}


@pytest.mark.parametrize("tool", ["resources_get", "resources_list"])
def test_certificate_maps_expiry_evidence_and_never_the_secret(tool):
    record = parse_payload(json.dumps(CERTIFICATE))
    payload = record if tool == "resources_get" else [record, {**record, "apiVersion": "unreviewed/v1"}]
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        mapper.map_call("kubernetes", tool, payload, call_id="c", called_at=CALLED_AT)
        assert graph.node_keys("Certificate") == ["shop/payments-tls"]
        props = _props(graph, "Certificate", "shop/payments-tls")
        # secretName is mapped as a name only; the Secret object is never a node.
        assert props["secret_name"] == "payments-tls"
        assert graph.node_keys("Secret") == []
        assert props["dns_names"] == ["payments.demo", "www.payments.demo"]
        assert props["not_after"] == "2026-11-22T10:00:00Z"
        assert props["renewal_time"] == "2026-11-21T10:00:00Z"
        # The Ready condition and reason wherever the condition list puts them.
        assert props["ready"] == "True" and props["ready_reason"] == "CertIssued"
        assert props["time"] == "2026-11-22T10:00:00Z" and props["time_meaning"] == "expires_at"


def test_certificate_dns_names_are_bounded():
    record = parse_payload(json.dumps(CERTIFICATE))
    record["spec"]["dnsNames"] = [f"name{i}.demo" for i in range(12)] + ["x" * 400]
    with SessionGraph() as graph:
        Mapper(graph, MAPPINGS).map_call("kubernetes", "resources_get", record, call_id="c", called_at=CALLED_AT)
        names = _props(graph, "Certificate", "shop/payments-tls")["dns_names"]
        assert len(names) == 10 and all(len(name) <= 253 for name in names)


def test_certificate_never_invents_the_referencing_ingress_or_gateway():
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        mapper.map_call("kubernetes", "resources_get", parse_payload(json.dumps(CERTIFICATE)),
                        call_id="c", called_at=CALLED_AT)
        secured = graph.db.execute(
            "MATCH ()-[r]->() WHERE type(r) = 'SECURES' RETURN count(r) AS n"
        ).fetchone()["n"]
        assert secured == 0
        assert graph.node_keys("Ingress") == [] and graph.node_keys("Gateway") == []


VOLUME = {
    "apiVersion": "longhorn.io/v1beta2",
    "kind": "Volume",
    "metadata": {"namespace": "longhorn-system", "name": "pvc-6b1f2d8e", "uid": "v1",
                 "creationTimestamp": "2026-11-10T09:00:00Z"},
    "spec": {"size": "10737418240"},
    "status": {
        "state": "attached",
        "robustness": "degraded",
        "kubernetesStatus": {
            "namespace": "shop",
            "pvcName": "payments-data",
            "workloadsStatus": [
                {"podName": "payments-9a1b", "podStatus": "Running",
                 "workloadName": "payments", "workloadType": "Deployment"},
                {"podName": "payments-9a1b", "podStatus": "Running",
                 "workloadName": "payments", "workloadType": "Deployment"},
            ],
        },
    },
}


@pytest.mark.parametrize("tool", ["resources_get", "resources_list"])
def test_longhorn_volume_maps_volume_pvc_and_the_pod_joins(tool):
    record = parse_payload(json.dumps(VOLUME))
    payload = record if tool == "resources_get" else [record]
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        mapper.map_call("kubernetes", tool, payload, call_id="v", called_at=CALLED_AT)
        assert graph.node_keys("Volume") == ["longhorn-system/pvc-6b1f2d8e"]
        volume = _props(graph, "Volume", "longhorn-system/pvc-6b1f2d8e")
        assert volume["robustness"] == "degraded" and volume["state"] == "attached"
        assert volume["size"] == "10737418240"
        assert volume["time_meaning"] == "created_at"
        # status.kubernetesStatus -> the PVC declared type, keyed namespace/name.
        assert graph.node_keys("PVC") == ["shop/payments-data"]
        pvc = _props(graph, "PVC", "shop/payments-data")
        assert pvc["pod_names"] == ["payments-9a1b"] and pvc["volume_name"] == "pvc-6b1f2d8e"
        mapper.map_call("kubernetes", "pods_get", {"metadata": {"namespace": "shop", "name": "payments-9a1b"}},
                        call_id="p", called_at=CALLED_AT)
        tool_path = GraphPathTool(graph, mapper)
        path = tool_path(start="Volume:longhorn-system/pvc-6b1f2d8e", end="Pod:shop/payments-9a1b")
        assert path["found"] and [hop["type"] for hop in path["edges"]] == ["BACKS", "USED_BY"]


def test_a_volume_without_kubernetes_status_maps_no_pvc():
    record = parse_payload(json.dumps(VOLUME))
    record["status"].pop("kubernetesStatus")
    with SessionGraph() as graph:
        Mapper(graph, MAPPINGS).map_call("kubernetes", "resources_get", record, call_id="v", called_at=CALLED_AT)
        assert graph.node_keys("Volume") == ["longhorn-system/pvc-6b1f2d8e"]
        assert graph.node_keys("PVC") == []


def test_observation_types_are_context_only_in_fix_scope():
    # fix_scope offers only table roles (decisions.md #26): every declared type
    # is context, never a fix candidate.
    for label in ("Metric", "Certificate", "Volume", "PVC"):
        assert ROLES.get(label, "context") == "context"
    assert ROLES["Pod"] == "pod"


def test_declared_types_are_shared_across_mapping_files(tmp_path):
    (tmp_path / "types.yaml").write_text(
        "server: alpha\ntypes:\n  Sample:\n    key: id\n    time_meaning: seen_at\n"
    )
    (tmp_path / "user.yaml").write_text(
        "server: beta\nread_tools: [samples_list]\n"
        "tools:\n  samples_list:\n    source: text\n    each: \"$[*]\"\n"
        "    node: Sample\n    key: id\n    props:\n      id: id\n    time: seen\n"
    )
    with SessionGraph() as graph:
        mapper = Mapper(graph, load_mappings(tmp_path))
        mapper.map_call("beta", "samples_list", [{"id": "a", "seen": "2026-11-15T10:00:00Z"}],
                        call_id="s", called_at=CALLED_AT)
        props = _props(graph, "Sample", "a")
        assert props["time"] == "2026-11-15T10:00:00Z" and props["time_meaning"] == "seen_at"


@pytest.mark.parametrize("value, expected", [
    (1794737160.0, "2026-11-15T10:06:00Z"),
    ("1794737160", "2026-11-15T10:06:00Z"),
    ("2026-11-15T10:06:12.500000Z", "2026-11-15T10:06:12Z"),
    ("2026-11-15T10:06:12+02:00", "2026-11-15T08:06:12Z"),
    (True, None),
    ("not a time", None),
    (None, None),
])
def test_iso_time_and_time_bucket_transforms(value, expected):
    from karto.mapper import TRANSFORMS
    assert TRANSFORMS["iso_time"](value) == expected
    bucket = TRANSFORMS["time_bucket"](value)
    assert bucket is None or bucket.endswith(":00Z")


@pytest.mark.parametrize("kind, value, nodes", [
    ("Volume", "longhorn.io/v1beta2", ["longhorn-system/pvc-6b1f2d8e", "shop/payments-data"]),
    # Only the real longhorn.io/v1beta2 shape splits; other records map nothing.
    ("Volume", "unversioned", []),
    ("PersistentVolumeClaim", "v1", []),
])
def test_only_longhorn_volumes_split_into_a_pvc_row(kind, value, nodes):
    record = parse_payload(json.dumps({**VOLUME, "kind": kind, "apiVersion": value}))
    with SessionGraph() as graph:
        Mapper(graph, MAPPINGS).map_call("kubernetes", "resources_get", record, call_id="v", called_at=CALLED_AT)
        assert sorted(graph.node_keys("Volume") + graph.node_keys("PVC")) == sorted(nodes)


def test_scripted_examples_run(tmp_path):
    for name in ("metrics-example.py", "certificate-example.py", "longhorn-example.py"):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / name), "--evidence-root", str(tmp_path)],
            capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, name + ": " + result.stderr
        assert "Ledger directory:" in result.stdout


def test_pods_top_observations_never_enter_source_time_order():
    # Review c4f8fb4 blocker 2: a call time is not a source time. The Pod's
    # startTime at 10:06:11 must never be ordered against a pods_top call at
    # 10:06:12; a Prometheus sample keeps its source time and does order.
    pod = {"metadata": {"namespace": "shop", "name": "payments-9a1b", "uid": "p1"},
           "status": {"startTime": "2026-11-15T10:06:11Z"}}
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        mapper.map_call("kubernetes", "pods_get", pod, call_id="pod", called_at=CALLED_AT)
        mapper.map_call("kubernetes", "pods_top", PODS_TOP, call_id="top", called_at="2026-11-15T10:06:12Z")
        tool = GraphPathTool(graph, mapper)
        path = tool(start="Metric:shop/payments-9a1b/memory/2026-11-15T10:06:00Z",
                    end="Pod:shop/payments-9a1b")
        assert path["found"]
        assert [n["key"] for n in path["time_order"]["nodes"]] == ["shop/payments-9a1b"]
        assert path["time_order"]["pairs"][0]["order"] == "unknown"
        # A Prometheus sample is dated by its sample time and orders normally.
        mapper.map_call("grafana", "query_prometheus",
                        _prom([1794737100.0, "500000000"]),  # 2026-11-15T10:05:00Z
                        call_id="q", called_at=CALLED_AT)
        path = tool(start="Metric:shop/payments-9a1b/container_memory_working_set_bytes/2026-11-15T10:05:00Z",
                    end="Pod:shop/payments-9a1b")
        assert path["found"]
        assert [n["key"] for n in path["time_order"]["nodes"]] == [
            "shop/payments-9a1b/container_memory_working_set_bytes/2026-11-15T10:05:00Z",
            "shop/payments-9a1b",
        ]
        assert path["time_order"]["pairs"][0]["order"] == "before"


def test_credential_tokens_never_reach_snapshot_answers_or_saved_paths(tmp_path):
    # Review c4f8fb4 blocker 1, through the real ProxyRuntime flow: the token
    # arrives in an ordinary mapped property and in Certificate.spec.secretName
    # and must not reach the browser snapshot, the answer or the path file.
    import asyncio
    from datetime import UTC, datetime

    from fastmcp import Client

    from karto.config import build_runtime
    from karto.proxy import ToolCallRecord
    from karto.snapshot import session_snapshot

    token = "n7f2q8z5b1x9c3v6m4k0j2h8g5d1s7a9_p6w3e8r2t5y0u4i1o9"
    certificate = {
        "apiVersion": "cert-manager.io/v1", "kind": "Certificate",
        "metadata": {"namespace": "shop", "name": "payments-tls"},
        "spec": {"secretName": token, "dnsNames": ["payments.demo"]},
        "status": {"notAfter": "2026-11-22T10:00:00Z",
                   "conditions": [{"type": "Ready", "status": "True", "reason": "CertIssued"}]},
    }
    event = {
        "apiVersion": "v1", "kind": "Event",
        "metadata": {"namespace": "shop", "name": "payments-9a1b.1", "uid": "e1"},
        "reason": "BackOff", "type": "Warning", "message": token,
        "involvedObject": {"kind": "Pod", "name": "payments-9a1b"},
    }
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    def record(tool, payload):
        return ToolCallRecord(
            call_id=tool, session_id="s", server="kubernetes", tool=tool,
            exposed_name="kubernetes_" + tool, arguments={}, result=payload,
            called_at=datetime.now(UTC), text=None,
        )

    try:
        runtime._process(record("resources_get", certificate))
        runtime._process(record("resources_get", event))

        async def ask():
            async with Client(runtime.proxy) as client:
                return await client.call_tool(
                    "graph_path", {"start": "Certificate:shop/payments-tls", "end_type": "Pod"})

        asyncio.run(ask())
        snapshot_json = json.dumps(session_snapshot(runtime))
    finally:
        runtime.close()

    directory = runtime.ledger.directory
    artifacts = [
        snapshot_json.encode(),
        (directory / "answers.jsonl").read_bytes(),
        b"".join(path.read_bytes() for path in directory.glob("path_*.rl")),
    ]
    for artifact in artifacts:
        assert token.encode() not in artifact
    # The records themselves still map: the certificate identity survives.
    assert b"shop/payments-tls" in artifacts[0]


@pytest.mark.parametrize("tool", ["resources_get", "resources_list"])
@pytest.mark.parametrize("certificate_first", [True, False])
def test_shipped_tls_consumers_join_only_namespace_qualified_secret_refs(tool, certificate_first):
    records = redact(parse_payload((ROOT / "fixtures/kubernetes/tls_consumers.yaml").read_text()))
    records.extend([
        {**records[0], "apiVersion": "networking.k8s.io/v1beta1",
         "metadata": {"namespace": "shop", "name": "unreviewed-ingress"}},
        {**records[2], "apiVersion": "gateway.networking.k8s.io/v1beta1",
         "metadata": {"namespace": "shop", "name": "unreviewed-gateway"}},
    ])
    certificate = redact(parse_payload(json.dumps(CERTIFICATE)))
    calls = [records] if tool == "resources_list" else list(records)
    calls.insert(0 if certificate_first else len(calls),
                 [certificate] if tool == "resources_list" else certificate)
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        for index, payload in enumerate(calls):
            mapper.map_call("kubernetes", tool, payload, call_id=f"tls-{index}", called_at=CALLED_AT)
        assert set(graph.node_keys("Ingress")) == {"shop/payments-ingress", "other/unrelated-ingress"}
        assert set(graph.node_keys("Gateway")) == {
            "shop/payments-gateway", "other/cross-namespace-gateway",
            "other/unrelated-gateway", "shop/non-secret-gateway",
        }
        assert graph.node_keys("Secret") == []
        assert _props(graph, "Ingress", "shop/payments-ingress")["secret_names"] == [
            "unrelated-tls", "payments-tls",
        ]
        assert _props(graph, "Gateway", "shop/payments-gateway")["secret_refs"] == [
            "shop/unrelated-tls", "shop/payments-tls",
        ]
        assert _props(graph, "Gateway", "shop/non-secret-gateway")["secret_refs"] == []
        secured = {
            (edge["from"]["key"], edge["to"]["key"])
            for edge in session_edges(graph) if edge["type"] == "SECURES"
        }
        assert secured == {
            ("shop/payments-tls", "shop/payments-ingress"),
            ("shop/payments-tls", "shop/payments-gateway"),
            ("shop/payments-tls", "other/cross-namespace-gateway"),
        }


@pytest.mark.parametrize("tool", ["resources_get", "resources_list"])
def test_gateway_certificate_reference_does_not_allow_a_secret_object(tool):
    record = parse_payload((ROOT / "fixtures/kubernetes/tls_consumers.yaml").read_text())[2]
    record["spec"]["listeners"][1]["tls"]["certificateRefs"] = [
        {"kind": "Secret", "name": "hidden-tls", "data": {"payload": "private"}},
        {"kind": "Secret", "name": "payments-tls"},
    ]
    payload = [record] if tool == "resources_list" else record
    with SessionGraph() as graph:
        result = Mapper(graph, MAPPINGS).map_call(
            "kubernetes", tool, payload, call_id="g", called_at=CALLED_AT,
        )
        assert result.skipped_secrets == 1
        assert _props(graph, "Gateway", "shop/payments-gateway")["secret_refs"] == ["shop/payments-tls"]
        assert graph.node_keys("Secret") == []


def session_edges(graph):
    return [
        {"type": row["type"], "from": {"key": row["from_key"]}, "to": {"key": row["to_key"]}}
        for row in graph.db.execute(
            "MATCH (a)-[r]->(b) RETURN type(r) AS type, a.key AS from_key, b.key AS to_key"
        ).fetchall()
    ]


@pytest.mark.parametrize("sample", [
    [1794737160.0],                         # one element: no value
    [1794737160.0, None],                   # null value
    [1794737160.0, {"bogus": "value"}],     # object value
    [1794737160.0, ""],                     # empty value
    [1794737160.0, "1", "extra"],           # three elements
    ["9" * 400, "1"],                       # unrepresentable timestamp
    [None, "1"],                            # missing timestamp
    ["2026-11-15T10:06:00", "1"],           # no timezone: never invent one
])
def test_malformed_instant_samples_never_map(sample):
    # Review c4f8fb4 blocker 4: the bounded instant sample is
    # [<finite timestamp>, "<value>"]; anything else maps nothing.
    payload = {"data": [{"metric": {"__name__": "container_memory_working_set_bytes",
                                    "namespace": "shop", "pod": "payments-9a1b"},
                         "value": sample}]}
    with SessionGraph() as graph:
        Mapper(graph, MAPPINGS).map_call("grafana", "query_prometheus", payload,
                                         call_id="q", called_at=CALLED_AT)
        assert graph.node_keys("Metric") == []


@pytest.mark.parametrize("bad", [
    ["9" * 400, "1"],                       # overflows the timestamp parse
    [1794737160.0, None],
    [10**400, "1"],                         # int -> float conversion overflows
    ["0001-01-01T00:00:00+01:00", "1"],    # parses, but UTC normalisation overflows
])
def test_malformed_sample_does_not_abort_valid_siblings(bad):
    good = {"metric": {"__name__": "container_memory_working_set_bytes",
                       "namespace": "shop", "pod": "payments-9a1b"},
            "value": [1794737160.0, "529530880"]}
    payload = {"data": [{"metric": good["metric"], "value": bad}, good]}
    with SessionGraph() as graph:
        Mapper(graph, MAPPINGS).map_call("grafana", "query_prometheus", payload,
                                         call_id="q", called_at=CALLED_AT)
        assert graph.node_keys("Metric") == [
            "shop/payments-9a1b/container_memory_working_set_bytes/2026-11-15T10:06:00Z"
        ]


@pytest.mark.parametrize("tool", ["resources_get", "resources_list"])
@pytest.mark.parametrize("marker", ["row", "@row"])
def test_forged_row_discriminator_never_mints_a_pvc(tool, marker):
    # Review c4f8fb4 blocker 5: only the validated Longhorn Volume transform
    # may mint a derived PVC row; an upstream field cannot impersonate one.
    record = {"kind": "Unrelated", "apiVersion": "other.example/v1", marker: "pvc",
              "namespace": "shop", "name": "invented",
              "pod_names": ["payments-9a1b"], "volume_name": "invented"}
    payload = record if tool == "resources_get" else [record]
    with SessionGraph() as graph:
        Mapper(graph, MAPPINGS).map_call("kubernetes", tool, payload,
                                         call_id="f", called_at=CALLED_AT)
        assert graph.node_keys("PVC") == [] and graph.node_keys("Volume") == []


KNOWN_SECRET_DRIVER = '''
import asyncio, json, sys
from datetime import UTC, datetime
from pathlib import Path

from fastmcp import Client

from karto.config import build_runtime
from karto.proxy import ToolCallRecord
from karto.redact import register_secret
from karto.snapshot import session_snapshot

ROOT = Path(sys.argv[1])
FULL = "container_memory_working_set_bytes"
PART = "usage_seconds"
# An accepted credential value (over the minimum length) that happens to equal
# an allowlisted metric name, and one registered as its substring.
register_secret(FULL)
register_secret(PART)
samples = [
    {"metric": {"__name__": FULL, "namespace": "shop", "pod": "payments-9a1b"},
     "value": [1794737160.0, "529530880"]},
    {"metric": {"__name__": "container_cpu_usage_seconds_total", "namespace": "shop", "pod": "payments-9a1b"},
     "value": [1794737160.0, "1"]},
]
runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=Path(sys.argv[2]))
try:
    runtime._process(ToolCallRecord(
        call_id="q", session_id="s", server="grafana", tool="query_prometheus",
        exposed_name="grafana_query_prometheus", arguments={},
        result={"data": samples}, called_at=datetime.now(UTC), text=None))

    async def ask():
        async with Client(runtime.proxy) as client:
            for key in ("container_memory_working_set_bytes/2026-11-15T10:06:00Z",
                        "container_cpu_usage_seconds_total/2026-11-15T10:06:00Z"):
                try:
                    await client.call_tool("graph_path",
                                           {"start": "Metric:shop/payments-9a1b/" + key, "end_type": "Pod"})
                except Exception:
                    pass  # an unmapped start refuses; the artifacts are what matter

    asyncio.run(ask())
    snapshot = session_snapshot(runtime)
finally:
    runtime.close()
assert not [n for n in snapshot["nodes"] if n["labels"] == ["Metric"]], "a registered name must not map"
directory = runtime.ledger.directory
artifacts = [json.dumps(snapshot).encode()]
if (directory / "answers.jsonl").exists():
    artifacts.append((directory / "answers.jsonl").read_bytes())
artifacts += [p.read_bytes() for p in directory.glob("path_*.rl")]
for artifact in artifacts:
    assert FULL.encode() not in artifact, "registered metric name leaked"
    assert PART.encode() not in artifact, "registered substring leaked"
print("CLEAN")
'''


def test_registered_secrets_never_survive_a_reviewed_metric_name(tmp_path):
    # Review ea1e6ec blocker 1: exact known-secret scrubbing runs first and
    # wins over the reviewed-metric-name exemption. register_secret is
    # process-global, so the regression runs in a subprocess of its own.
    driver = tmp_path / "driver.py"
    driver.write_text(KNOWN_SECRET_DRIVER)
    result = subprocess.run(
        [sys.executable, str(driver), str(ROOT), str(tmp_path / "ev")],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("CLEAN")


def test_malformed_metric_names_never_abort_valid_siblings(tmp_path):
    # Review ea1e6ec blocker 2: an object or list __name__ must not raise in
    # redaction (set membership) and take the valid sibling samples with it.
    from datetime import UTC, datetime

    from karto.config import build_runtime
    from karto.proxy import ToolCallRecord
    from karto.snapshot import session_snapshot

    bad = [
        {"metric": {"__name__": {}, "namespace": "shop", "pod": "payments-9a1b"},
         "value": [1794737160.0, "1"]},
        {"metric": {"__name__": [], "namespace": "shop", "pod": "payments-9a1b"},
         "value": [1794737160.0, "1"]},
    ]
    good = {"metric": {"__name__": "container_memory_working_set_bytes",
                       "namespace": "shop", "pod": "payments-9a1b"},
            "value": [1794737160.0, "529530880"]}
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:
        runtime._process(ToolCallRecord(
            call_id="q", session_id="s", server="grafana", tool="query_prometheus",
            exposed_name="grafana_query_prometheus", arguments={},
            result={"data": bad + [good]}, called_at=datetime.now(UTC), text=None))
        snapshot = session_snapshot(runtime)
    finally:
        runtime.close()
    keys = [n["props"]["key"] for n in snapshot["nodes"] if n["labels"] == ["Metric"]]
    assert keys == ["shop/payments-9a1b/container_memory_working_set_bytes/2026-11-15T10:06:00Z"]
