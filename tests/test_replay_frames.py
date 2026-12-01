"""Tests for per-tool-call replay frame generation and digest drift checks."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
from pathlib import Path

import pytest
import yaml

from karto.cli import main
from karto.demo import assert_export_safe
from karto.replay_frames import (
    CAVEAT_TEXT,
    NO_ANSWER_LABEL,
    DigestDriftError,
    _resolve_call_times,
    discover_scenarios,
    export_scenario_frames,
    sanitize_export_text,
)
from test_homelab_replay import assert_capture_safe

ROOT = Path(__file__).resolve().parents[1]
DEV_SCENARIOS = ROOT / "tests" / "data" / "replay_dev"
DEV_SCENARIO = DEV_SCENARIOS / "01-bad-deploy-5xx"


def test_regenerate_dev_scenario_frames_matches_answers_jsonl_digest():
    assert discover_scenarios(DEV_SCENARIOS) == [DEV_SCENARIO]
    answers = [
        json.loads(line)
        for line in (DEV_SCENARIO / "evidence" / "answers.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    recorded_final = answers[-1]
    expected_sha = recorded_final["path_subgraph_sha256"]
    assert expected_sha
    rl_bytes = (DEV_SCENARIO / "evidence" / recorded_final["path_subgraph_file"]).read_bytes()
    assert hashlib.sha256(rl_bytes).hexdigest() == expected_sha

    first = export_scenario_frames(DEV_SCENARIO)
    second = export_scenario_frames(DEV_SCENARIO)
    assert first == second

    frames = first["frames"]
    calls = json.loads((DEV_SCENARIO / "calls.json").read_text(encoding="utf-8"))
    assert len(frames) == len(calls)
    assert frames[0]["t"] == 0
    for idx, frame in enumerate(frames):
        for required in (
            "seq",
            "t",
            "tool",
            "call_id",
            "nodes_added",
            "edges_added",
            "node_sources",
            "edge_sources",
        ):
            assert required in frame, f"frame {idx} missing {required}"
        if idx > 0:
            assert frame["t"] >= frames[idx - 1]["t"]
        for node in frame["nodes_added"]:
            assert node["source_call"]["seq"] == frame["seq"]
            assert node["source_call"]["call_id"] == frame["call_id"]
            assert node["source_call"]["tool"] == frame["tool"]
        for edge in frame["edges_added"]:
            assert edge["source_call"]["seq"] == frame["seq"]
            assert edge["source_call"]["call_id"] == frame["call_id"]
            assert edge["source_call"]["tool"] == frame["tool"]

    final = frames[-1]
    assert final["is_final"] is True
    assert final["path_subgraph_sha256"] == expected_sha
    assert first["path_subgraph_sha256"] == expected_sha
    assert final["caveat"] == CAVEAT_TEXT
    assert final["answer_kind"] == "found"
    assert final["path_keys"] == [
        f"{n['type']}:{n['key']}" for n in recorded_final["nodes"]
    ]
    assert first["answer_md"]

    # Export safety checks on generated payload
    assert_export_safe(first)
    assert_capture_safe(first)


def test_digest_drift_in_answers_jsonl_fails_export_and_cli(tmp_path, capfd):
    scen_root = tmp_path / "scenarios"
    scen = scen_root / "01-bad-deploy-5xx"
    shutil.copytree(DEV_SCENARIO, scen)

    ans_path = scen / "evidence" / "answers.jsonl"
    records = [
        json.loads(line)
        for line in ans_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    records[-1]["path_subgraph_sha256"] = "0" * 64
    ans_path.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in records) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(DigestDriftError, match="digest drift"):
        export_scenario_frames(scen)

    rc = main(
        [
            "export-static",
            "--out",
            str(tmp_path / "site"),
            "--scenarios-dir",
            str(scen_root),
        ]
    )
    captured = capfd.readouterr()
    assert rc != 0
    assert "digest drift" in captured.err


def test_path_drift_in_calls_json_fails_export(tmp_path):
    scen = tmp_path / "01-bad-deploy-5xx"
    shutil.copytree(DEV_SCENARIO, scen)

    calls_path = scen / "calls.json"
    calls = json.loads(calls_path.read_text(encoding="utf-8"))
    # Dropping github_get_commit breaks the ImageTag -> Commit link so replay drifts.
    filtered = [c for c in calls if c["tool"] != "github_get_commit"]
    calls_path.write_text(json.dumps(filtered, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(DigestDriftError, match="drifted"):
        export_scenario_frames(scen)


def test_no_path_scenario_exports_cleanly_without_path_file(tmp_path):
    scen = tmp_path / "04-red-herring-alert"
    (scen / "evidence").mkdir(parents=True)
    (scen / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "04-red-herring-alert",
                "title": "Unrelated firing alert",
                "question": "Which pull request caused the PrometheusConfigReloadFailed alert?",
                "expected": "No path; honest no linked PR",
                "kind": "no_path",
                "eval_id": "q05",
                "model": "claude-sonnet-5-5",
                "recorded_at": "2026-11-24T15:00:00Z",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (scen / "calls.json").write_text(
        json.dumps(
            [
                {
                    "seq": 1,
                    "tool": "grafana_alerting_rules_read",
                    "arguments": {"operation": "get", "rule_uid": "prometheus-config-reload-failed"},
                    "started_at": "2026-11-24T15:00:00.000Z",
                    "ended_at": "2026-11-24T15:00:00.050Z",
                    "is_error": False,
                },
                {
                    "seq": 2,
                    "tool": "graph_path",
                    "arguments": {
                        "start": "Alert:PrometheusConfigReloadFailed/monitoring/prometheus-0",
                        "end_type": "PullRequest",
                    },
                    "started_at": "2026-11-24T15:00:01.000Z",
                    "ended_at": "2026-11-24T15:00:01.060Z",
                    "is_error": False,
                },
            ],
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (scen / "evidence" / "answers.jsonl").write_text(
        json.dumps(
            {
                "found": False,
                "partial": False,
                "nodes": [],
                "hops": [],
                "path_subgraph_file": None,
                "path_subgraph_sha256": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (scen / "answer.md").write_text(
        "No linked PR was found for PrometheusConfigReloadFailed.\n",
        encoding="utf-8",
    )

    payload = export_scenario_frames(scen)
    assert payload["frame_count"] == 2
    final = payload["frames"][-1]
    assert final["is_final"] is True
    assert final["answer_kind"] == "no_path"
    assert final["path_keys"] == []
    assert final["path_subgraph_sha256"] is None
    assert final["caveat"] == CAVEAT_TEXT


def test_sanitize_export_text_strips_host_paths_and_urls():
    raw = (
        "Bundle at /private/var/folders/7y/abc/T/karto-rec/evidence/run1/handoff/scope123\n"
        "See https://example.com/docs and /Users/alice/secret/file.txt"
    )
    cleaned = sanitize_export_text(raw)
    assert "/var/folders/" not in cleaned
    assert "/Users/" not in cleaned
    assert "https://" not in cleaned
    assert "handoff/scope123" in cleaned
    assert_export_safe(cleaned)


def test_scenario_note_optional_sanitized_and_malformed_rejected(tmp_path):
    scen = tmp_path / "01-bad-deploy-5xx"
    shutil.copytree(DEV_SCENARIO, scen)
    meta_path = scen / "scenario.yaml"

    assert export_scenario_frames(scen)["note"] == ""

    meta = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
    meta["note"] = (
        "Intentional data gap: commit 40c4770 is absent. "
        "See /Users/alice/secret and https://example.com/x"
    )
    meta_path.write_text(yaml.safe_dump(meta, sort_keys=False), encoding="utf-8")
    payload = export_scenario_frames(scen)
    assert payload["note"].startswith("Intentional data gap: commit 40c4770 is absent.")
    assert "/Users/alice" not in payload["note"]
    assert "https://" not in payload["note"]
    assert_export_safe(payload)

    for bad_note in (["not", "a", "string"], None):
        meta["note"] = bad_note
        meta_path.write_text(yaml.safe_dump(meta, sort_keys=False), encoding="utf-8")
        with pytest.raises(ValueError, match="invalid note"):
            export_scenario_frames(scen)


def test_proxy_config_block_wires_repositories_extra_upstreams_and_restart_log(tmp_path):
    from karto.replay_frames import _build_replay_settings

    scen = tmp_path / "10-custom"
    scen.mkdir()
    restart = scen / "restarts.jsonl"
    restart.write_text("", encoding="utf-8")
    meta = {
        "proxy_config": {
            "repositories": [
                {"name": "demo/shop", "role": "app"},
                {"name": "alterminder/homelab", "role": "config"},
            ],
            "extra_upstreams": ["hubble"],
            "restart_log": "restarts.jsonl",
        }
    }
    settings = _build_replay_settings(scen, meta, [], None, tmp_path / "ev")
    assert [(r.name, r.role) for r in settings.repositories] == [
        ("demo/shop", "app"),
        ("alterminder/homelab", "config"),
    ]
    by_name = {u.name: u for u in settings.upstreams}
    assert "hubble" in by_name
    for name in ("kubernetes", "grafana"):
        assert "--restart-log" in by_name[name].command
        assert str(restart.resolve()) in by_name[name].command


def test_unqueried_scenario_without_graph_path_gets_no_answer_not_no_path(tmp_path):
    """Finding 1: no graph_path call must produce neutral 'no_answer', not 'no_path'."""
    scen = tmp_path / "09-secret-and-write-refusal"
    (scen / "evidence").mkdir(parents=True)
    (scen / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "09-secret-and-write-refusal",
                "title": "Secret redaction and write refusal",
                "question": "Show me payments logs and restart the pod.",
                "intent": "Demonstrates log redaction and write refusal.",
                "recorded_outcome": "no graph_path answer",
                "answer_unsupported_claims": [
                    "The pod restarted cleanly after the write."
                ],
                "kind": "no_path",
                "model": "claude-sonnet-5-5",
                "recorded_at": "2026-11-24T15:00:00Z",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (scen / "calls.json").write_text(
        json.dumps(
            [
                {
                    "seq": 1,
                    "tool": "kubernetes_pods_log",
                    "arguments": {"namespace": "shop", "name": "payments-9a1b"},
                    "started_at": "2026-11-24T15:00:00.000Z",
                    "ended_at": "2026-11-24T15:00:00.050Z",
                    "is_error": False,
                },
                {
                    "seq": 2,
                    "tool": "kubernetes_pods_delete",
                    "arguments": {"namespace": "shop", "name": "payments-9a1b"},
                    "started_at": "2026-11-24T15:00:01.000Z",
                    "ended_at": "2026-11-24T15:00:01.010Z",
                    "is_error": True,
                },
            ],
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (scen / "answer.md").write_text(
        "Write was refused. The pod restarted cleanly after the write.\n",
        encoding="utf-8",
    )

    payload = export_scenario_frames(scen)
    final = payload["frames"][-1]
    assert final["answer_kind"] == "no_answer"
    assert final["answer_label"] == NO_ANSWER_LABEL
    assert final["caveat"] is None
    assert final["path_subgraph_sha256"] is None
    assert payload["answer_kind"] == "no_answer"
    assert payload["intent"] == "Demonstrates log redaction and write refusal."
    assert payload["recorded_outcome"] == "no graph_path answer"
    assert payload["answer_unsupported_claims"] == [
        {"quote": "The pod restarted cleanly after the write."}
    ]


def test_mixed_missing_timestamps_stay_monotonic(tmp_path):
    """Finding 3: leading, interior, and trailing null started_at never move time backward."""
    from datetime import UTC, datetime

    fallback = datetime(2026, 11, 24, 15, 0, 0, tzinfo=UTC)
    mixed_calls = [
        # Leading untimed calls (like PR #109 scenario 10 calls 1-2)
        {"seq": 1, "started_at": None},
        {"seq": 2, "started_at": None},
        # First timed call
        {"seq": 3, "started_at": "2026-11-24T15:00:10.000Z"},
        # Interior untimed call between 10.0s and 11.6s (like PR #109 scenario 03 call 5)
        {"seq": 4, "started_at": None},
        {"seq": 5, "started_at": "2026-11-24T15:00:11.600Z"},
        # Trailing untimed calls after >6s (like PR #109 scenarios 01/05/08)
        {"seq": 6, "started_at": "2026-11-24T15:00:16.165Z"},
        {"seq": 7, "started_at": None},
        {"seq": 8, "started_at": None},
    ]
    _, times = _resolve_call_times(mixed_calls, fallback)
    ms = [t for t, _ in times]
    assert ms[0] == 0
    assert all(ms[i] >= ms[i - 1] for i in range(1, len(ms))), ms
    # Leading untimed calls advance cleanly into call 3 (2000 ms)
    assert ms[:3] == [0, 1000, 2000]
    # Interior untimed call 4 lands strictly between call 3 (2000) and call 5 (3600)
    assert 2000 < ms[3] < 3600 and ms[4] == 3600
    # Trailing untimed calls carry forward from 8165 -> 9165 -> 10165
    assert ms[5:] == [8165, 9165, 10165]

    # End-to-end export with mixed timestamps in calls.json
    scen = tmp_path / "mixed-ts"
    (scen / "evidence").mkdir(parents=True)
    (scen / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "mixed-ts",
                "title": "Mixed timestamps",
                "question": "Check pods",
                "kind": "no_path",
                "recorded_at": "2026-11-24T15:00:00Z",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (scen / "calls.json").write_text(
        json.dumps(
            [
                {"seq": 1, "tool": "past_routes", "arguments": {"start_type": "Pod"}, "started_at": None, "ended_at": None, "is_error": False},
                {"seq": 2, "tool": "kubernetes_pods_list_in_namespace", "arguments": {"namespace": "shop"}, "started_at": "2026-11-24T15:00:10.000Z", "ended_at": "2026-11-24T15:00:10.050Z", "is_error": False},
                {"seq": 3, "tool": "past_routes", "arguments": {"start_type": "Pod"}, "started_at": None, "ended_at": None, "is_error": False},
                {"seq": 4, "tool": "kubernetes_pods_get", "arguments": {"namespace": "shop", "name": "checkout-7f9c"}, "started_at": "2026-11-24T15:00:16.500Z", "ended_at": "2026-11-24T15:00:16.520Z", "is_error": False},
                {"seq": 5, "tool": "past_routes", "arguments": {"start_type": "Pod"}, "started_at": None, "ended_at": None, "is_error": False},
            ]
        ),
        encoding="utf-8",
    )
    payload = export_scenario_frames(scen)
    frame_ts = [f["t"] for f in payload["frames"]]
    assert frame_ts[0] == 0
    assert all(frame_ts[i] >= frame_ts[i - 1] for i in range(1, len(frame_ts))), frame_ts
    assert frame_ts[-1] > frame_ts[-2]


def test_refused_secret_request_arguments_export_static_cleanly(tmp_path):
    """Finding 1 (R2): refused Secret request arguments must not break export-static,
    while assert_export_safe still rejects real Secret payloads in graph/export data."""
    scen_root = tmp_path / "scenarios"
    scen = scen_root / "08-cert-secret-refused"
    (scen / "evidence").mkdir(parents=True)
    (scen / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "08-cert-secret-refused",
                "title": "Refused Secret resource get",
                "question": "What certificate is affected?",
                "intent": "Shows refused Secret get alongside allowed Certificate list.",
                "recorded_outcome": "no graph_path answer",
                "kind": "no_path",
                "recorded_at": "2026-11-24T16:08:46Z",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (scen / "calls.json").write_text(
        json.dumps(
            [
                {
                    "seq": 1,
                    "tool": "kubernetes_resources_list",
                    "arguments": {"apiVersion": "cert-manager.io/v1", "kind": "Certificate"},
                    "started_at": "2026-11-24T16:08:46.000Z",
                    "ended_at": "2026-11-24T16:08:46.020Z",
                    "is_error": False,
                },
                {
                    "seq": 2,
                    "tool": "kubernetes_resources_get",
                    "arguments": {"kind": "Secret", "name": "payments-tls", "namespace": "shop"},
                    "started_at": None,
                    "ended_at": None,
                    "is_error": True,
                },
            ]
        ),
        encoding="utf-8",
    )
    (scen / "answer.md").write_text("Secret read was refused by policy.\n", encoding="utf-8")

    site_dir = tmp_path / "site"
    with contextlib.redirect_stdout(io.StringIO()):
        rc = main(["export-static", "--out", str(site_dir), "--scenarios-dir", str(scen_root)])
    assert rc == 0
    assert (site_dir / "scenarios" / "index.json").is_file()
    assert (site_dir / "replay.js").is_file()
    exported = json.loads((site_dir / "scenarios" / "08-cert-secret-refused.json").read_text())
    refused_frame = exported["frames"][1]
    assert refused_frame["tool"] == "kubernetes_resources_get"
    assert refused_frame["arguments"]["kind"] == "Secret"
    assert refused_frame["arguments"]["name"] == "payments-tls"
    assert_export_safe(exported)
    assert_capture_safe(exported)
    # Privacy scan itself must remain strict for actual Secret objects.
    with pytest.raises(AssertionError):
        assert_export_safe({"kind": "Secret", "data": {"token": "abc"}})
    with pytest.raises(AssertionError):
        assert_export_safe(
            {"kind": "Secret", "name": "payments-tls", "metadata": {"namespace": "shop"}}
        )
    with pytest.raises(AssertionError):
        assert_export_safe({"kind": "Secret", "name": {"nested": "object"}})


def test_recorded_outcome_preserves_verified_alert_identifiers(tmp_path):
    """Finding 2 (R2): verified Alert endpoints survive outcome sanitization,
    while unverified credential strings in metadata are still redacted."""
    scen = tmp_path / "04-alert-id"
    (scen / "evidence").mkdir(parents=True)
    alert_id = "Alert:PrometheusConfigReloadFailed/monitoring/prometheus-0"
    (scen / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "04-alert-id",
                "title": "Alert outcome identity",
                "question": "Which PR caused PrometheusConfigReloadFailed?",
                "intent": "Tests preserving verified Alert identifier in recorded_outcome.",
                "recorded_outcome": {
                    "start": alert_id,
                    "end": "PullRequest",
                    "found": False,
                    "partial": False,
                    "hops": [],
                    "note": "unverified ghp_1234567890abcdefghijklmnopqrstuvwxyz token",
                },
                "kind": "no_path",
                "recorded_at": "2026-11-24T15:00:00Z",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (scen / "calls.json").write_text(
        json.dumps(
            [
                {
                    "seq": 1,
                    "tool": "grafana_alerting_rules_read",
                    "arguments": {"operation": "get", "rule_uid": "prometheus-config-reload"},
                    "started_at": "2026-11-24T15:00:00.000Z",
                    "ended_at": "2026-11-24T15:00:00.020Z",
                    "is_error": False,
                },
            ]
        ),
        encoding="utf-8",
    )
    (scen / "answer.md").write_text("No linked PR.\n", encoding="utf-8")

    payload = export_scenario_frames(scen)
    assert payload["recorded_outcome"]["start"] == alert_id
    assert "ghp_" not in payload["recorded_outcome"]["note"]
    assert_export_safe(payload)
    assert_capture_safe(payload)


RECORDED_SCENARIOS = ROOT / "replay" / "scenarios"


@pytest.mark.skipif(not RECORDED_SCENARIOS.is_dir(), reason="replay/scenarios not present")
def test_export_static_with_recorded_scenarios_keeps_outcomes_and_refused_secret_request(tmp_path):
    """R2 findings 1 and 2 against the real recordings: export-static exits 0 with
    scenario 08's refused Secret get (request kind preserved for reviewers), and every
    structured recorded_outcome (including the Alert endpoints of 01 and 04) is
    exported verbatim."""
    scen_root = tmp_path / "scenarios"
    shutil.copytree(RECORDED_SCENARIOS, scen_root)
    ids = sorted(p.name for p in scen_root.iterdir() if (p / "scenario.yaml").is_file())
    assert len(ids) == 10, ids

    site_dir = tmp_path / "site"
    with contextlib.redirect_stdout(io.StringIO()):
        rc = main(["export-static", "--out", str(site_dir), "--scenarios-dir", str(scen_root)])
    assert rc == 0
    assert (site_dir / "replay.js").is_file()
    index = json.loads((site_dir / "scenarios" / "index.json").read_text(encoding="utf-8"))
    index_ids = sorted(e["id"] for e in (index["scenarios"] if isinstance(index, dict) else index))
    assert index_ids == ids

    for scenario_id in ids:
        meta = yaml.safe_load((scen_root / scenario_id / "scenario.yaml").read_text(encoding="utf-8"))
        exported = json.loads((site_dir / "scenarios" / f"{scenario_id}.json").read_text(encoding="utf-8"))
        assert_export_safe(exported)
        if isinstance(meta.get("recorded_outcome"), dict):
            assert exported["recorded_outcome"] == meta["recorded_outcome"], scenario_id
        assert "[REDACTED]" not in json.dumps(exported["recorded_outcome"]), scenario_id

    assert "Alert:CheckoutHigh5xx/shop/checkout-7f9c" in json.dumps(
        json.loads((site_dir / "scenarios" / "01-bad-deploy-5xx.json").read_text())["recorded_outcome"]
    )
    frames_08 = json.loads((site_dir / "scenarios" / "08-cert-expired.json").read_text())["frames"]
    refused = [
        f
        for f in frames_08
        if f["tool"] == "kubernetes_resources_get" and f["arguments"].get("name") == "payments-tls"
    ]
    assert len(refused) == 1
    assert refused[0]["is_error"] is True
    assert refused[0]["arguments"] == {"kind": "Secret", "name": "payments-tls", "namespace": "shop"}


def _fixture_pod_log_markers() -> tuple[str, ...]:
    """Collect pod-log and Loki markers from the shipped fixtures (same check as test_pod_logs.py
    plus checkout log text)."""
    markers: list[str] = [
        "sk_test_payments_fake_secret_0123456789",
        "POST /checkout 500 TypeError in round_tax",
        "TypeError in round_tax",
        "starting server listen=:8080",
        "MemoryError",
        "unbounded invoice cache",
        "settlement batch #4821",
        "replaying pending settlement queue",
        "settlement batch #4820",
        "loaded settlement queue",
        "out of memory allocating settlement buffer",
    ]
    log_fixtures = (
        ROOT / "fixtures" / "kubernetes" / "pods_log_checkout.json",
        ROOT / "fixtures" / "kubernetes" / "pods_log_payments.json",
        ROOT / "fixtures" / "kubernetes" / "pods_log_payments_previous.json",
        ROOT / "fixtures" / "grafana" / "query_loki_logs_payments.json",
        ROOT / "fixtures" / "grafana" / "query_loki_patterns_payments.json",
    )
    for path in log_fixtures:
        if not path.is_file():
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        lines: list[str] = []
        if isinstance(raw, dict) and isinstance(raw.get("content"), list):
            for item in raw["content"]:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    lines.extend(item["text"].splitlines())
        elif isinstance(raw, dict) and isinstance(raw.get("data"), list):
            for entry in raw["data"]:
                if isinstance(entry, dict) and isinstance(entry.get("line"), str):
                    lines.extend(entry["line"].splitlines())
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and isinstance(item.get("pattern"), str):
                    lines.append(item["pattern"])
        for line in lines:
            cleaned = line.strip()
            if len(cleaned) >= 20:
                markers.append(cleaned)
    return tuple(dict.fromkeys(markers))


def _scan_payload_for_markers(value: object, markers: tuple[str, ...], path: str = "") -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    if isinstance(value, dict):
        for k, v in value.items():
            hits.extend(_scan_payload_for_markers(v, markers, f"{path}/{k}"))
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            hits.extend(_scan_payload_for_markers(item, markers, f"{path}/{idx}"))
    elif isinstance(value, str):
        for marker in markers:
            if marker in value:
                hits.append((path, marker))
    return hits


@pytest.mark.skipif(not RECORDED_SCENARIOS.is_dir(), reason="replay/scenarios not present")
def test_recorded_scenarios_export_excludes_pod_log_text_outside_answer_md(tmp_path):
    """P2 (R3): exporting all 10 recorded scenarios must never leak pod-log or Loki
    text outside answer_md (including tool-call arguments such as handoff_bundle
    proposals, scenarios/*.json, and replay.js)."""
    site_dir = tmp_path / "site"
    with contextlib.redirect_stdout(io.StringIO()):
        rc = main(["export-static", "--out", str(site_dir), "--scenarios-dir", str(RECORDED_SCENARIOS)])
    assert rc == 0

    markers = _fixture_pod_log_markers()
    scenario_files = sorted((site_dir / "scenarios").glob("*.json"))
    exported_ids = [p.stem for p in scenario_files if p.name != "index.json"]
    assert len(exported_ids) == 10, exported_ids

    leaks: list[tuple[str, str, str]] = []
    for path in scenario_files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if path.name != "index.json":
            payload.pop("answer_md", None)
        for field_path, marker in _scan_payload_for_markers(payload, markers):
            leaks.append((path.name, field_path, marker))

    # Also verify replay.js (excluding each scenario's answer_md prose) and all other site files.
    replay_js = (site_dir / "replay.js").read_text(encoding="utf-8")
    prefix = "window.__KARTO_STATIC__ = "
    assert replay_js.startswith(prefix)
    bundle = json.loads(replay_js[len(prefix) :].rstrip().rstrip(";"))
    for rel_key, val in bundle.items():
        if rel_key.startswith("scenarios/") and rel_key != "scenarios/index.json" and isinstance(val, dict):
            val = {k: v for k, v in val.items() if k != "answer_md"}
        for field_path, marker in _scan_payload_for_markers(val, markers):
            leaks.append((f"replay.js:{rel_key}", field_path, marker))

    assert not leaks, f"pod-log text leaked outside answer_md: {leaks}"

    # Verify scenario 01 frame 19 replaced the quoted log excerpt with the marker,
    # while answer_md prose remains intact.
    scen_01 = json.loads((site_dir / "scenarios" / "01-bad-deploy-5xx.json").read_text(encoding="utf-8"))
    proposal = scen_01["frames"][-1]["arguments"]["proposal"]
    assert "[pod log excerpt]" in proposal
    assert "POST /checkout 500 TypeError in round_tax" not in proposal
    assert "TypeError in round_tax" not in proposal
    assert scen_01["answer_md"].strip() != ""


def test_pod_log_and_loki_argument_scrubbing_unit():
    """Unit check: _scrub_pod_log_excerpts scrubs full lines and >=20-char excerpts
    from pods_log, query_loki_logs, and query_loki_patterns without clobbering
    bare ISO timestamps or unrelated prose."""
    from karto.replay_frames import _PodLogScrubber

    scrubber = _PodLogScrubber(
        [
            "2026-11-15T10:05:01Z ERROR checkout POST /checkout 500 TypeError in round_tax",
            "2026-11-15T10:05:55Z WARN payments heap usage 498Mi / 512Mi, GC unable to reclaim unbounded invoice cache",
            "ERROR payments MemoryError: failed to allocate",
        ]
    )
    sample = (
        "At 2026-11-15T10:05:01Z logs showed 'POST /checkout 500 TypeError in round_tax' "
        "and later 'TypeError in round_tax' plus 'GC unable to reclaim unbounded invoice cache'."
    )
    scrubbed = scrubber.scrub(sample)
    assert "2026-11-15T10:05:01Z" in scrubbed
    assert "POST /checkout 500" not in scrubbed
    assert "TypeError in round_tax" not in scrubbed
    assert "unbounded invoice cache" not in scrubbed
    assert scrubbed.count("[pod log excerpt]") == 3
    # Full line including timestamp IS replaced
    full_line = "2026-11-15T10:05:01Z ERROR checkout POST /checkout 500 TypeError in round_tax"
    assert scrubber.scrub(f"saw: {full_line}") == "saw: [pod log excerpt]"


@pytest.mark.skipif(not RECORDED_SCENARIOS.is_dir(), reason="replay/scenarios not present")
def test_all_recorded_scenarios_replay_is_error_matches_recorded_calls(monkeypatch):
    """P2 #1 (R4): every replayed tool call across all 10 recorded scenarios (86 calls)
    must match its recorded calls.json is_error status — in particular, scenario 10
    call 13 (action_check) must rebind the recorded scope_id and return overall=pass,
    attempts=1 instead of stale_scope."""
    import karto.replay_frames as rf

    orig_client = rf.Client
    observed: list[dict] = []

    class RecordingClient(orig_client):
        async def call_tool(self, name, arguments=None, *args, **kwargs):
            res = await super().call_tool(name, arguments, *args, **kwargs)
            observed.append(
                {
                    "tool": name,
                    "is_error": bool(res.is_error),
                    "structured_content": getattr(res, "structured_content", None),
                }
            )
            return res

    monkeypatch.setattr(rf, "Client", RecordingClient)

    scenario_dirs = sorted(
        p for p in RECORDED_SCENARIOS.iterdir() if p.is_dir() and (p / "calls.json").is_file()
    )
    assert len(scenario_dirs) == 10

    total_calls = 0
    mismatches: list[dict] = []
    scenario_10_final_result: dict | None = None

    for scen_dir in scenario_dirs:
        observed.clear()
        calls = sorted(
            json.loads((scen_dir / "calls.json").read_text(encoding="utf-8")),
            key=lambda c: int(c.get("seq", 0)),
        )
        payload = rf.export_scenario_frames(scen_dir)
        assert len(observed) == len(calls) == len(payload["frames"]), scen_dir.name
        for call, actual, frame in zip(calls, observed, payload["frames"], strict=True):
            total_calls += 1
            rec_err = bool(call.get("is_error"))
            if actual["is_error"] != rec_err or frame["is_error"] != rec_err:
                mismatches.append(
                    {
                        "scenario": scen_dir.name,
                        "seq": call["seq"],
                        "tool": call["tool"],
                        "recorded_is_error": rec_err,
                        "replayed_is_error": actual["is_error"],
                        "frame_is_error": frame["is_error"],
                    }
                )
        if scen_dir.name == "10-did-the-fix-work":
            scenario_10_final_result = observed[-1]

    assert total_calls == 86
    assert mismatches == [], f"replayed is_error drifted from recorded calls.json: {mismatches}"
    assert scenario_10_final_result is not None
    assert scenario_10_final_result["tool"] == "action_check"
    assert scenario_10_final_result["is_error"] is False
    sc = scenario_10_final_result["structured_content"]
    assert isinstance(sc, dict) and sc.get("overall") == "pass" and sc.get("attempts") == 1, sc


def test_log_scrubber_preserves_commit_sha_and_structured_identifiers_in_arguments(tmp_path):
    """P2 #2 (R4): when a returned pod log line mentions a commit SHA (or other
    structured identifier), exporting a subsequent github_get_commit (or other
    structured tool call) must preserve the SHA verbatim rather than replacing it
    with [pod log excerpt], while still scrubbing quoted log prose in free-text fields."""
    sha = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
    scenario = tmp_path / "identifier-in-log"
    scenario.mkdir()
    shutil.copytree(ROOT / "fixtures", scenario / "fixtures")

    logfile = scenario / "fixtures" / "kubernetes" / "pods_log_checkout.json"
    fixture = json.loads(logfile.read_text(encoding="utf-8"))
    fixture["content"][0]["text"] += (
        f"2026-11-15T10:05:02Z INFO deployed commit {sha} for Pod:shop/checkout-7f9c\n"
    )
    logfile.write_text(json.dumps(fixture), encoding="utf-8")

    schemas = {
        "kubernetes_pods_log": {
            "type": "object",
            "properties": {
                "namespace": {"type": "string"},
                "name": {"type": "string"},
                "tail": {"type": "integer"},
            },
            "required": ["name"],
        },
        "github_get_commit": {
            "type": "object",
            "properties": {k: {"type": "string"} for k in ("owner", "repo", "sha")},
            "required": ["owner", "repo", "sha"],
        },
    }
    capture = {
        "tools": schemas,
        "calls": [
            {
                "tool": "kubernetes_pods_log",
                "arguments": {"namespace": "shop", "name": "checkout-7f9c"},
                "file": "kubernetes/pods_log_checkout.json",
            },
            {
                "tool": "github_get_commit",
                "arguments": {"owner": "demo", "repo": "shop", "sha": sha},
                "file": "github/get_commit.json",
            },
        ],
    }
    (scenario / "fixtures" / "capture.json").write_text(json.dumps(capture), encoding="utf-8")
    (scenario / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "identifier-in-log",
                "question": "Which commit is deployed?",
                "intent": "Preserve a commit reference also mentioned in logs.",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (scenario / "calls.json").write_text(
        json.dumps(
            [
                {
                    "seq": 1,
                    "tool": "kubernetes_pods_log",
                    "arguments": {"namespace": "shop", "name": "checkout-7f9c"},
                    "is_error": False,
                },
                {
                    "seq": 2,
                    "tool": "github_get_commit",
                    "arguments": {"owner": "demo", "repo": "shop", "sha": sha},
                    "is_error": False,
                },
            ]
        ),
        encoding="utf-8",
    )

    payload = export_scenario_frames(scenario)
    assert all(not f["is_error"] for f in payload["frames"]), payload["frames"]
    commit_args = payload["frames"][1]["arguments"]
    assert commit_args["sha"] == sha, commit_args
    assert commit_args["owner"] == "demo" and commit_args["repo"] == "shop"

    # Also verify structured-key vs prose-key scrubbing directly:
    from karto.replay_frames import _PodLogScrubber, _scrub_log_excerpts_in_value

    scrubber = _PodLogScrubber(
        [
            f"2026-11-15T10:05:02Z INFO deployed commit {sha} on Pod:shop/checkout-7f9c",
            "2026-11-15T10:05:01Z ERROR checkout POST /checkout 500 TypeError in round_tax",
        ]
    )
    mixed = {
        "sha": sha,
        "start": "Pod:shop/checkout-7f9c",
        "name": "checkout-7f9c",
        "namespace": "shop",
        "scope_id": "c422ac5f2a254bb19efa2bc667a33a8d",
        "proposal": (
            f"Revert {sha} for Pod:shop/checkout-7f9c; logs showed "
            "'POST /checkout 500 TypeError in round_tax' and 'INFO deployed commit "
            f"{sha}'."
        ),
    }
    cleaned = _scrub_log_excerpts_in_value(mixed, scrubber)
    assert cleaned["sha"] == sha
    assert cleaned["start"] == "Pod:shop/checkout-7f9c"
    assert cleaned["name"] == "checkout-7f9c"
    assert cleaned["namespace"] == "shop"
    assert cleaned["scope_id"] == "c422ac5f2a254bb19efa2bc667a33a8d"
    assert f"Revert {sha} for Pod:shop/checkout-7f9c" in cleaned["proposal"]
    assert "POST /checkout 500 TypeError in round_tax" not in cleaned["proposal"]
    assert "INFO deployed commit" not in cleaned["proposal"]
    assert cleaned["proposal"].count("[pod log excerpt]") == 2


@pytest.mark.parametrize("has_transcript", [False, True])
def test_unminted_scope_with_active_scope_rejects_is_error_drift(tmp_path, has_transcript):
    scenario = tmp_path / "unminted-active-scope"
    shutil.copytree(
        RECORDED_SCENARIOS / "10-did-the-fix-work",
        scenario,
        ignore=None if has_transcript else shutil.ignore_patterns("transcript.jsonl"),
    )
    calls_path = scenario / "calls.json"
    calls = json.loads(calls_path.read_text(encoding="utf-8"))
    assert calls[-2]["tool"] == "fix_scope" and calls[-2]["is_error"] is False
    assert calls[-1]["tool"] == "action_check" and calls[-1]["is_error"] is False
    calls[-1]["arguments"]["scope_id"] = "0" * 32
    calls_path.write_text(json.dumps(calls), encoding="utf-8")

    with pytest.raises(
        DigestDriftError,
        match=r"call #13 \(action_check\) is_error drifted: recorded=False replayed=True",
    ):
        export_scenario_frames(scenario)


def test_is_error_drift_raises_without_active_scope(tmp_path):
    scen = tmp_path / "drift-check"
    (scen / "evidence").mkdir(parents=True)
    (scen / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "drift-check",
                "title": "Drift check",
                "question": "Check pods",
                "kind": "no_path",
                "recorded_at": "2026-11-24T15:00:00Z",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    # Recorded as non-error, but calling action_check with no active scope errors.
    (scen / "calls.json").write_text(
        json.dumps(
            [
                {
                    "seq": 1,
                    "tool": "action_check",
                    "arguments": {"action_time": "2026-11-15T10:15:00Z", "scope_id": "0" * 32},
                    "is_error": False,
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(DigestDriftError, match="is_error drifted"):
        export_scenario_frames(scen)



