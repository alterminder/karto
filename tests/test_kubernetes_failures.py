from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from karto.graph import SessionGraph
from karto.graph_tools import GraphPathTool
from karto.mapper import Mapper, load_mappings
from karto.redact import REDACTED, redact

ROOT = Path(__file__).resolve().parents[1]
CALL_TIME = "2026-11-17T12:00:00Z"
POD = {
    "kind": "Pod",
    "metadata": {"namespace": "shop", "name": "payments-9a1b", "uid": "payments-uid"},
    "spec": {"containers": [{"name": "payments", "image": "registry/payments:abc123"}]},
}


def _map(mapper, tool, payload, call_id="call"):
    return mapper.map_call("kubernetes", tool, redact(payload), call_id=call_id, called_at=CALL_TIME)


def _props(graph, label, key):
    return graph.db.execute(
        f"MATCH (n:{label} {{key: $key}}) RETURN properties(n) AS props", {"key": key}
    ).fetchall()[0]["props"]


@pytest.mark.parametrize("tool", ["pods_get", "pods_list", "pods_list_in_namespace"])
@pytest.mark.parametrize("state,reason", [
    ("running", None), ("waiting", "CrashLoopBackOff"),
    ("waiting", "ImagePullBackOff"), ("waiting", "ErrImagePull"), ("terminated", "Error"),
])
def test_first_container_failure_status_survives_both_pod_envelopes(tool, state, reason):
    pod = copy.deepcopy(POD)
    pod["spec"]["containers"][0]["resources"] = {"limits": {"memory": "512Mi"}}
    pod["status"] = {"containerStatuses": [
        {"name": "payments", "restartCount": 7, "state": {state: {"reason": reason}},
         "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137,
                                      "finishedAt": "2026-11-15T10:06:00Z"}}},
        {"name": "sidecar", "restartCount": 999, "state": {"waiting": {"reason": "Other"}}},
    ]}
    payload = pod if tool == "pods_get" else yaml.safe_dump([pod])
    with SessionGraph() as graph:
        _map(Mapper(graph, load_mappings(ROOT / "mappings")), tool, payload)
        props = _props(graph, "Pod", "shop/payments-9a1b")
        assert props["state"] == state
        assert props["restart_count"] == 7
        assert props["last_termination_reason"] == "OOMKilled"
        assert props["last_exit_code"] == 137
        assert props["last_terminated_at"] == "2026-11-15T10:06:00Z"
        assert props["memory_limit"] == "512Mi"
        if state == "waiting":
            assert props["waiting_reason"] == reason
        else:
            assert "waiting_reason" not in props


def test_missing_container_status_is_not_inferred_from_pod_phase():
    pod = copy.deepcopy(POD)
    pod["status"] = {"phase": "Running", "containerStatuses": []}
    with SessionGraph() as graph:
        _map(Mapper(graph, load_mappings(ROOT / "mappings")), "pods_get", pod)
        props = _props(graph, "Pod", "shop/payments-9a1b")
        assert not set(props) & {"state", "restart_count", "waiting_reason", "last_termination_reason",
                                 "last_exit_code", "last_terminated_at", "memory_limit"}


@pytest.mark.parametrize("tool", ["pods_get", "pods_list", "pods_list_in_namespace"])
@pytest.mark.parametrize("new_status", [
    {"containerStatuses": [{"restartCount": 8, "state": {"running": {}}}]},
    {"containerStatuses": []},
    None,
], ids=["running", "empty", "missing"])
def test_new_pod_observation_replaces_container_status_without_losing_provenance(tool, new_status):
    pod = copy.deepcopy(POD)
    pod["spec"]["containers"][0]["resources"] = {"limits": {"memory": "512Mi"}}
    pod["status"] = {"startTime": "2026-11-15T10:03:00Z", "containerStatuses": [
        {"restartCount": 7, "state": {"waiting": {"reason": "CrashLoopBackOff"}},
         "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137,
                                      "finishedAt": "2026-11-15T10:06:00Z"}}},
    ]}
    with SessionGraph() as graph:
        mapper = Mapper(graph, load_mappings(ROOT / "mappings"))
        _map(mapper, "pods_get", pod, "failing")
        pod.pop("status")
        pod["metadata"].pop("uid")
        pod["spec"]["containers"][0].pop("resources")
        if new_status is not None:
            pod["status"] = new_status
        _map(mapper, tool, pod if tool == "pods_get" else yaml.safe_dump([pod]), "newer")
        props = _props(graph, "Pod", "shop/payments-9a1b")
        assert not set(props) & {"waiting_reason", "last_termination_reason", "last_exit_code",
                                 "last_terminated_at"}
        if new_status and new_status["containerStatuses"]:
            assert props["state"] == "running" and props["restart_count"] == 8
        else:
            assert not set(props) & {"state", "restart_count"}
        assert props["uid"] == "payments-uid" and props["memory_limit"] == "512Mi"
        assert props["time"] == "2026-11-15T10:03:00Z"
        assert mapper._node_props[("Pod", "shop/payments-9a1b")] == {
            k: v for k, v in props.items() if k != "key"
        }
        observations = graph.run_read_only(
            "MATCH (t:ToolCall)-[:OBSERVED]->(p:Pod {key: $key}) RETURN t.call_id AS call_id",
            {"key": "shop/payments-9a1b"},
        )
        assert {row["call_id"] for row in observations} == {"failing", "newer"}
        path = GraphPathTool(graph, mapper)(start="Pod:shop/payments-9a1b", end_type="ImageTag")
        assert path["found"] and path["edges"][0]["call_ids"] == ["failing", "newer"]


@pytest.mark.parametrize("event_first", [True, False])
def test_compact_events_join_only_pods_and_keep_source_time_with_redacted_bounded_message(event_first):
    event = {"Namespace": "SHOP", "Timestamp": "2026-11-15 10:07:00 +0000 UTC",
             "Type": "Warning", "Reason": "BackOff",
             "InvolvedObject": {"apiVersion": "v1", "Kind": "Pod", "Name": "payments-9a1b"},
             "Message": "token ghp_1234567890abcdefghijklmnopqrstuvwxyz " + "x" * 3000}
    nonpod = copy.deepcopy(event)
    nonpod["InvolvedObject"]["Kind"] = "Deployment"
    other = copy.deepcopy(POD)
    other["metadata"]["namespace"] = "staging"
    with SessionGraph() as graph:
        mapper = Mapper(graph, load_mappings(ROOT / "mappings"))
        calls = [("events_list", yaml.safe_dump([event, nonpod])), ("pods_list", yaml.safe_dump([POD, other]))]
        for i, (tool, payload) in enumerate(calls if event_first else reversed(calls)):
            _map(mapper, tool, payload, str(i))
        assert graph.node_keys("Event") == ["SHOP/payments-9a1b/BackOff"]
        props = _props(graph, "Event", "SHOP/payments-9a1b/BackOff")
        assert props["reason"] == "BackOff" and props["type"] == "Warning"
        assert REDACTED in props["message"] and "ghp_" not in props["message"]
        assert len(props["message"]) <= 1000
        assert "count" not in props and "first_timestamp" not in props
        assert props["time"] == "2026-11-15T10:07:00Z" and props["time_meaning"] == "event_time"
        path = GraphPathTool(graph, mapper)(start="Event:SHOP/payments-9a1b/BackOff", end_type="ImageTag")
        assert path["found"]
        assert [(n["type"], n["key"]) for n in path["nodes"]] == [
            ("Event", "SHOP/payments-9a1b/BackOff"), ("Pod", "shop/payments-9a1b"), ("ImageTag", "docker.io/registry/payments:abc123")]
        assert path["edges"][0]["type"] == "EVENT_ON"


def test_compact_event_time_does_not_claim_latest_series_observation():
    event = {"apiVersion": "v1", "kind": "Event",
             "metadata": {"namespace": "shop", "name": "payments-backoff.abc"},
             "involvedObject": {"kind": "Pod", "name": "payments-9a1b"},
             "reason": "BackOff", "eventTime": "2026-11-15T10:00:00Z",
             "series": {"count": 7, "lastObservedTime": "2026-11-15T10:07:00Z"}}
    # v0.1.3 selects eventTime before series.lastObservedTime in the compact envelope.
    compact = {"Namespace": "shop", "InvolvedObject": {"Kind": "Pod", "Name": "payments-9a1b"},
               "Reason": "BackOff", "Timestamp": "2026-11-15 10:00:00 +0000 UTC"}
    with SessionGraph() as graph:
        mapper = Mapper(graph, load_mappings(ROOT / "mappings"))
        _map(mapper, "pods_get", POD, "pod")
        _map(mapper, "resources_get", event, "full")
        _map(mapper, "events_list", yaml.safe_dump([compact]), "compact")
        path_tool = GraphPathTool(graph, mapper)
        compact_path = path_tool(start="Event:shop/payments-9a1b/BackOff", end_type="Pod")
        full_path = path_tool(start="Event:shop/payments-backoff.abc", end_type="Pod")
        assert compact_path["found"] and full_path["found"]
        compact_time = compact_path["time_order"]["nodes"][0]
        full_time = full_path["time_order"]["nodes"][0]
        assert compact_time["time"] == "2026-11-15T10:00:00Z"
        assert compact_time["time_meaning"] == "event_time"
        assert full_time["time"] == "2026-11-15T10:07:00Z"
        assert full_time["time_meaning"] == "last_seen"


@pytest.mark.parametrize("tool", ["resources_get", "resources_list"])
@pytest.mark.parametrize("modern", [False, True])
def test_full_events_preserve_identity_count_and_observation_times(tool, modern):
    event = {"apiVersion": "events.k8s.io/v1" if modern else "v1", "kind": "Event",
             "metadata": {"namespace": "shop", "name": "payments-oom.abc", "uid": "event-uid"},
             "reason": "OOMKilling", "type": "Warning"}
    obj = {"kind": "Pod", "name": "payments-9a1b"}
    if modern:
        event.update(regarding=obj, note="Memory limit reached", eventTime="2026-11-15T10:05:00Z",
                     series={"count": 7, "lastObservedTime": "2026-11-15T10:07:00Z"})
    else:
        event.update(involvedObject=obj, message="Memory limit reached", count=7,
                     firstTimestamp="2026-11-15T10:05:00Z", lastTimestamp="2026-11-15T10:07:00Z")
    nonpod = copy.deepcopy(event)
    nonpod["regarding" if modern else "involvedObject"]["kind"] = "Node"
    nonpod["metadata"]["name"] = "node-event"
    with SessionGraph() as graph:
        mapper = Mapper(graph, load_mappings(ROOT / "mappings"))
        _map(mapper, "pods_get", POD, "pod")
        for i, record in enumerate([event, nonpod]):
            payload = record if tool == "resources_get" else yaml.safe_dump([record])
            _map(mapper, tool, payload, f"event-{i}")
        assert graph.node_keys("Event") == ["shop/payments-oom.abc"]
        props = _props(graph, "Event", "shop/payments-oom.abc")
        assert props["uid"] == "event-uid" and props["count"] == 7
        assert props["first_timestamp"] == "2026-11-15T10:05:00Z"
        assert props["last_timestamp"] == "2026-11-15T10:07:00Z"
        assert props["time"] == props["last_timestamp"] and props["time_meaning"] == "last_seen"
        assert GraphPathTool(graph, mapper)(start="Event:shop/payments-oom.abc", end_type="Pod")["found"]


def test_event_without_timestamps_or_count_leaves_them_absent():
    event = {"apiVersion": "v1", "kind": "Event", "metadata": {"namespace": "shop", "name": "e"},
             "involvedObject": {"kind": "Pod", "name": "payments-9a1b"}, "reason": "BackOff"}
    with SessionGraph() as graph:
        _map(Mapper(graph, load_mappings(ROOT / "mappings")), "resources_get", event)
        props = _props(graph, "Event", "shop/e")
        assert not set(props) & {"count", "first_timestamp", "last_timestamp", "time", "time_meaning"}
