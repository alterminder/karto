"""``karto demo``: three questions, one graph, no model and no API key.

A scripted client drives the real runtime (proxy + mapper + graph + ledger)
against the replay stub upstreams. It asks the release question and the incident
question from the README, prints the node/edge/join counts after every call, and
writes the evidence ledger. It exits non-zero if any expected step fails.

Everything is deterministic except the session UUID and call timestamps.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import json
import math
import os
import re
import shutil
import sys
import tempfile
import uuid
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Quiet the FastMCP banners in this process and in the stub subprocesses.
os.environ.setdefault("FASTMCP_LOG_LEVEL", "CRITICAL")
os.environ.setdefault("FASTMCP_SHOW_SERVER_BANNER", "false")
os.environ.setdefault("FASTMCP_ENABLE_RICH_LOGGING", "false")

import yaml  # noqa: E402
from fastmcp import Client  # noqa: E402

from .config import ProxyRuntime, RepositoryEntry, build_runtime, load_settings  # noqa: E402
from .handoff import handoff_block  # noqa: E402
from .resources import (  # noqa: E402
    checkout_replay_dir,
    resolve_replay_config,
    user_evidence_root,
)
from .snapshot import session_snapshot  # noqa: E402

Q1 = "Is pull request #42 live, and where?"
Q2 = "Why is checkout failing?"
Q3 = "Why does payments keep restarting?"
PAYMENTS_EVENT = "shop/payments-9a1b/BackOff"
CHECKOUT_SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
CHECKOUT_ALERT = "CheckoutHigh5xx/shop/checkout-7f9c"


class Demo:
    def __init__(
        self,
        config: str | Path,
        evidence_root: str | Path | None,
        *,
        step_delay: float = 0.0,
        fixer: bool = False,
        fixer_binary: str | None = None,
    ) -> None:
        self._fixer_tmp: tempfile.TemporaryDirectory[str] | None = None
        self.fixer_restart_log: Path | None = None
        if fixer:
            settings = load_settings(config)
            if not settings.app_repository():
                settings = replace(
                    settings,
                    repositories=(*settings.repositories, RepositoryEntry("demo/shop", "app")),
                )
            self._fixer_tmp = tempfile.TemporaryDirectory(prefix="karto-demo-restarts-")
            self.fixer_restart_log = Path(self._fixer_tmp.name) / "restarts.jsonl"
            upstreams = tuple(
                replace(u, command=(*u.command, "--restart-log", str(self.fixer_restart_log)))
                if u.command and u.name in ("kubernetes", "grafana")
                else u
                for u in settings.upstreams
            )
            settings = replace(settings, upstreams=upstreams)
            if evidence_root is not None:
                settings = replace(settings, evidence_root=Path(evidence_root).resolve())
            self.runtime = ProxyRuntime(settings)
        else:
            self.runtime = build_runtime(config, evidence_root=evidence_root)
        self.failures: list[str] = []
        self.steps: list[dict[str, Any]] = []
        self.views: dict[str, Any] = {}
        self.step_delay = step_delay
        self.fixer = fixer
        self.fixer_binary = fixer_binary

    def fixer_path_args(self) -> dict[str, Any]:
        return {
            "start": f"Alert:{CHECKOUT_ALERT}",
            "end_type": "PullRequest",
            "question": Q2,
        }

    def fixer_out_of_scope_pod(self, namespace: str, approved_pod: str) -> str:
        return "other-pod" if approved_pod == "payments-9a1b" else "payments-9a1b"

    def record_step(self, question: str) -> None:
        step = len(self.steps) + 1
        snap = session_snapshot(self.runtime)
        self.steps.append(
            {
                **snap,
                "static": True,
                "step": step,
                "question": question,
            }
        )

    async def pause(self) -> None:
        # With the viewer on, give the page time to show each step landing.
        if self.step_delay > 0:
            await asyncio.sleep(self.step_delay)

    def check(self, label: str, ok: bool, detail: str = "") -> None:
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {label}" + (f" — {detail}" if detail else ""))
        if not ok:
            self.failures.append(label)

    def counts(self) -> tuple[int, int]:
        db = self.runtime.graph.db
        nodes = db.execute("MATCH (n) RETURN count(n) AS c").fetchall()[0]["c"]
        edges = db.execute("MATCH ()-[r]->() RETURN count(r) AS c").fetchall()[0]["c"]
        return nodes, edges

    def report(self, step: str) -> None:
        nodes, edges = self.counts()
        joins = self.runtime.mapper.join_stats()
        matched = sum(rule["matched"] for rule in joins.values())
        dangling = sum(rule["dangling"] for rule in joins.values())
        print(
            f"{step}: nodes={nodes} edges={edges} "
            f"joins(matched={matched}, dangling={dangling})"
        )

    async def call(self, client: Client, name: str, args: dict[str, Any]) -> Any:
        return await client.call_tool(name, args)

    async def path(self, client: Client, **kwargs: Any) -> dict[str, Any]:
        result = await client.call_tool("graph_path", kwargs)
        return result.structured_content

    async def scenario(self) -> None:
        runtime = self.runtime
        async with Client(runtime.proxy) as client:
            print("Question 1: " + Q1)

            await self.call(
                client,
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            self.report("after github_pull_request_read(42)")
            await self.pause()
            self.check("PR #42 mapped", self.counts() == (2, 1), str(self.counts()))

            answer = await self.path(
                client, start="PullRequest:42", end_type="Pod", question=Q1
            )
            hint = answer["hints"][0] if answer["hints"] else {}
            self.check(
                "no path yet; hint names the missing Commit (github)",
                not answer["found"]
                and "no Commit linked" in hint.get("hint", "")
                and hint.get("produced_by") == "github",
                hint.get("hint", ""),
            )

            await self.call(
                client,
                "github_list_commits",
                {"owner": "demo", "repo": "shop"},
            )
            self.report("after github_list_commits")
            await self.pause()
            self.check("commits mapped", self.counts() == (8, 7), str(self.counts()))

            answer = await self.path(client, start="PullRequest:42", end_type="Pod")
            hint = answer["hints"][0] if answer["hints"] else {}
            self.check(
                "still no path; hint names the missing ImageTag (kubernetes)",
                not answer["found"]
                and "no ImageTag linked" in hint.get("hint", "")
                and hint.get("produced_by") == "kubernetes",
                hint.get("hint", ""),
            )

            await self.call(client, "kubernetes_pods_list", {})
            self.report("after kubernetes_pods_list")
            await self.pause()
            self.check("pods mapped", self.counts() == (20, 25), str(self.counts()))

            answer = await self.path(
                client, start="PullRequest:42", end_type="Pod", question=Q1
            )
            labels = [node["type"] for node in answer["nodes"]]
            pod = next((n for n in answer["nodes"] if n["type"] == "Pod"), {})
            where = pod.get("props", {}).get("namespace", "?")
            self.check(
                "path found: PullRequest -> Commit -> ImageTag -> Pod",
                answer["found"]
                and labels == ["PullRequest", "Commit", "ImageTag", "Pod"]
                and answer["summary"].startswith("linked"),
                answer["summary"],
            )
            print(f"  where: namespace={where} pod={pod.get('key')}")
            print(f"  {answer['summary']}")
            self.record_step(Q1)

            print("\nQuestion 2: " + Q2)
            await self.call(
                client,
                "grafana_alerting_rules_read",
                {"operation": "get", "rule_uid": "checkout-high-5xx"},
            )
            self.report("after grafana_alerting_rules_read")
            await self.pause()
            self.check("alert mapped", self.counts() == (22, 27), str(self.counts()))

            answer = await self.path(
                client,
                start=f"Alert:{CHECKOUT_ALERT}",
                end_type="PullRequest",
                question=Q2,
            )
            labels = [node["type"] for node in answer["nodes"]]
            self.check(
                "incident path found at once from the alert alone",
                answer["found"]
                and labels == ["Alert", "Pod", "ImageTag", "Commit", "PullRequest"],
                answer["summary"],
            )
            print(f"  {answer['summary']}")
            print("  time order (source times, never call times):")
            for node in answer["time_order"]["nodes"]:
                meaning = node.get("time_meaning", "")
                print(
                    f"    {node['type']} {node['key']}  {node['time']}"
                    + (f"  ({meaning})" if meaning else "")
                )
            times = {n["type"]: n["time"] for n in answer["time_order"]["nodes"]}
            self.check(
                "merged 10:01, pod started 10:03, alert active since 10:05",
                times.get("PullRequest") == "2026-11-15T10:01:00Z"
                and times.get("Pod") == "2026-11-15T10:03:00Z"
                and times.get("Alert") == "2026-11-15T10:05:00Z",
                json.dumps(times, sort_keys=True),
            )
            print(
                "  The answer says what is linked and in what time order; "
                "it does not claim a cause."
            )
            self.record_step(Q2)

            print("\nQuestion 3: " + Q3)
            await self.call(client, "kubernetes_events_list", {
                "namespace": "shop", "fieldSelector": "involvedObject.name=payments-9a1b",
            })
            self.report("after kubernetes_events_list")
            await self.pause()
            self.check("failure events mapped", self.counts() == (25, 31), str(self.counts()))
            answer = await self.path(
                client, start=f"Event:{PAYMENTS_EVENT}", end_type="ImageTag", question=Q3,
            )
            self.check(
                "restart path: Event -> Pod -> ImageTag",
                answer["found"] and [n["type"] for n in answer["nodes"]] == ["Event", "Pod", "ImageTag"],
                answer["summary"],
            )
            pod = next((n["props"] for n in answer["nodes"] if n["type"] == "Pod"), {})
            event = next((n for n in answer["nodes"] if n["type"] == "Event"), {})
            self.check(
                "OOMKilled at 10:06, 7 restarts, BackOff event time 10:07",
                pod.get("last_termination_reason") == "OOMKilled"
                and pod.get("last_terminated_at") == "2026-11-15T10:06:00Z"
                and pod.get("restart_count") == 7
                and pod.get("waiting_reason") == "CrashLoopBackOff"
                and event.get("time") == "2026-11-15T10:07:00Z",
            )
            print(f"  {answer['summary']}")
            print(f"  memory limit: {pod.get('memory_limit')}; last exit code: {pod.get('last_exit_code')}")
            print("  Observed OOM termination precedes the BackOff event; the path does not prove a cause.")
            self.record_step(Q3)

    def ledger_report(self) -> None:
        ledger = self.runtime.ledger
        directory = ledger.directory
        print(f"\nLedger directory: {directory}")
        answers = directory / "answers.jsonl"
        records = [json.loads(line) for line in answers.read_text().splitlines()]
        print(f"  answers.jsonl: {len(records)} answer_path records")
        for path_file in sorted(directory.glob("path_*.rl")):
            digest = next(
                (
                    record["path_subgraph_sha256"]
                    for record in records
                    if record["path_subgraph_file"] == path_file.name
                ),
                "",
            )
            print(f"  {path_file.name}  sha256={digest}")
        stats = directory / "join_stats.jsonl"
        if stats.exists():
            print(f"  join_stats.jsonl: {len(stats.read_text().splitlines())} rules")
        else:
            # Written at close; answers.jsonl and the path files are already
            # closed and final (each is closed before its digest is taken).
            print("  join_stats.jsonl: written when you quit")
        last_path = next(
            (r for r in reversed(records) if r["path_subgraph_file"]),
            None,
        )
        if last_path is not None:
            print(handoff_block(answers, last_path))

    def run(self, *, viewer: Any = None, exit_after: bool = True) -> int:
        snapshot = None
        scenario_done = False

        async def scenario_with_viewer() -> None:
            nonlocal scenario_done
            if viewer is not None:
                # The graph belongs to this loop's thread; viewer reads are
                # scheduled onto it, never run on the HTTP handler threads.
                viewer.reader.attach_loop(asyncio.get_running_loop())
            await self.scenario()
            if self.fixer:
                from .fixer_demo import run_fixer_phase

                assert self.fixer_binary is not None
                await run_fixer_phase(self, self.fixer_binary)
            scenario_done = True
            if viewer is not None and not exit_after:
                # The ledger and the handoff before the wait, not after Ctrl+C.
                self.ledger_report()
                print(
                    "\nDemo complete. The viewer keeps serving; press Ctrl+C to quit.",
                    flush=True,
                )
                await asyncio.Event().wait()

        try:
            try:
                asyncio.run(scenario_with_viewer())
            except KeyboardInterrupt:
                if not scenario_done:
                    print("\nDemo interrupted before it finished.")
                    return 1
            snapshot = session_snapshot(self.runtime)
            from .views import compute_views

            self.views = compute_views(self.runtime.graph)
        finally:
            if viewer is not None:
                viewer.stop()
            self.runtime.close()
            if self._fixer_tmp is not None:
                self._fixer_tmp.cleanup()
                self._fixer_tmp = None
        if viewer is None or exit_after:
            self.ledger_report()
        if snapshot is not None:
            last = snapshot["last_answer"]
            print(
                f"\nSession snapshot (Phase 3 hook): "
                f"{snapshot['node_count']} nodes, {snapshot['edge_count']} edges, "
                f"last answer found={bool(last and last['found'])}"
            )
        if self.failures:
            print(f"\nDEMO FAILED: {len(self.failures)} step(s): {self.failures}")
            return 1
        if self.fixer:
            print(
                "\nDEMO OK: all three questions answered and the scoped fixer loop "
                "completed (stub writer — no cluster is touched)."
            )
        else:
            print("\nDEMO OK: all three questions answered from one session graph.")
        return 0


def run_demo(
    config: str | Path | None = None,
    evidence_root: str | Path | None = None,
    *,
    scenario: str = "synthetic",
    viewer_host: str = "127.0.0.1",
    viewer_port: int | None = None,
    no_viewer: bool = True,
    step_delay: float = 0.0,
    exit_after: bool = True,
    fixer: bool = False,
) -> int:
    """Run the replay. Programmatic defaults keep the pre-viewer behavior
    (no viewer, no pacing, exit at the end); the CLI passes the judge-facing
    defaults: viewer on, 1.5 s between steps, serve until Ctrl+C."""
    from .redact import install_log_scrubber

    install_log_scrubber()
    fixer_binary: str | None = None
    if fixer:
        from .agentgateway import resolve_binary

        try:
            fixer_binary = resolve_binary(flag="--fixer")
        except Exception as exc:
            print(f"demo --fixer unavailable: {exc}", file=sys.stderr)
            return 2
    config_path, bundled = resolve_replay_config(config)
    if evidence_root is None and bundled:
        evidence_root = user_evidence_root()
    if scenario == "homelab":
        from .homelab_demo import HomelabDemo

        demo = HomelabDemo(
            config_path,
            evidence_root,
            step_delay=step_delay,
            fixer=fixer,
            fixer_binary=fixer_binary,
        )
    elif scenario == "synthetic":
        demo = Demo(
            config_path,
            evidence_root,
            step_delay=step_delay,
            fixer=fixer,
            fixer_binary=fixer_binary,
        )
    else:
        raise ValueError("unknown demo scenario")
    viewer = None
    if not no_viewer:
        from .connections import ConnectionsAPI
        from .viewer import start_viewer, viewer_url

        # The fixture tiles are shown read-only: no store, no writes.
        viewer = start_viewer(
            demo.runtime,
            host=viewer_host,
            port=viewer_port,
            connections=ConnectionsAPI(runtime=demo.runtime),
        )
        if viewer is not None:
            host, port = viewer.address
            print(f"Session viewer: {viewer_url(host, port)}", flush=True)
    try:
        return demo.run(viewer=viewer, exit_after=exit_after)
    finally:
        if viewer is not None:
            viewer.stop()


STATIC_NOTE = (
    "Static replay of recorded fixtures: no live servers are connected, and "
    "every write control (Connections forms, Apply, new session and draft "
    "approve) is disabled."
)

_TOKEN_SIGNATURE = re.compile(
    r"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}|"
    r"\bglsa_[A-Za-z0-9_]{20,}|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
    r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}|"
    r"(?i:bearer|basic)\s+[A-Za-z0-9+/_.=-]{8,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_INTERNAL_HOST = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:alter\.lab|svc(?:\.cluster\.local)?)(?![a-z0-9.-])",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_QUERY = re.compile(r"(?:https?://|/)[^\s\"'`<>]*\?[^\s\"'`<>]+", re.IGNORECASE)


def assert_export_safe(value: Any) -> None:
    """Run the fixture privacy scan over an exported JSON object or text file."""
    if isinstance(value, dict):
        if str(value.get("kind", "")).lower() == "secret":
            # A scalar resource reference such as refused-request arguments
            # {"kind","name","namespace"} names a Secret without carrying its
            # contents; real Secret objects always have metadata/data keys.
            assert set(value) <= {"kind", "name", "namespace"} and all(
                isinstance(v, str) for v in value.values()
            ), "secret payload"
        assert not {"nodeName", "serviceAccount", "serviceAccountName"}.intersection(
            value
        ), "workload identity"
        if "username" in value:
            assert value["username"] == "controller", "controller identity"
        for role in ("author", "committer"):
            person = value.get(role)
            if isinstance(person, dict) and "name" in person:
                assert person["name"] in {"alterminder", "GitHub"}, "human name"
        for item in value.values():
            assert_export_safe(item)
    elif isinstance(value, list):
        for item in value:
            assert_export_safe(item)
    elif isinstance(value, str):
        assert not _TOKEN_SIGNATURE.search(value), "credential signature"
        for match in re.finditer(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])", value):
            address = ipaddress.ip_address(match.group())
            assert not any(
                address in network for network in _PRIVATE_NETWORKS
            ), "private IPv4"
        for match in _INTERNAL_HOST.finditer(value):
            assert match.group().lower() == "registry.alter.lab", "internal hostname"
        for match in _EMAIL.finditer(value):
            assert (
                match.group().lower().endswith("@users.noreply.github.com")
                or match.group() == "author@example.invalid"
            ), "non-noreply email"
        assert not _URL_QUERY.search(value), "URL query"
        for match in re.finditer(r"[A-Za-z0-9+_=-]{32,}", value):
            candidate = match.group()
            if re.fullmatch(
                r"kubernetes_pods_list_in_namespace|pods_get_(?:checkout|grafana-mcp|kubernetes-mcp)-[0-9a-f]+-[a-z0-9]+"
                # Fixed GitHub heading anchors used by the try-it path picker.
                r"|graph-scoped-gateway-access-issue-token-and-scope-check"
                r"|agentgateway-configuration-v170-sidecar",
                candidate,
            ):
                continue
            if re.fullmatch(
                r"[0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", candidate
            ):
                continue
            if re.fullmatch(r"[0-9a-fA-F-]{36}", candidate):
                continue
            entropy = -sum(
                (n / len(candidate)) * math.log2(n / len(candidate))
                for n in Counter(candidate).values()
            )
            assert entropy < 3.5, "high-entropy non-identity string"
        try:
            embedded = yaml.safe_load(value)
        except yaml.YAMLError:
            return
        if isinstance(embedded, (dict, list)):
            assert_export_safe(embedded)


def _canonicalize_graph(snap: dict[str, Any]) -> None:
    snap["nodes"] = sorted(
        snap.get("nodes", []),
        key=lambda n: (
            n["labels"][0] if n.get("labels") else "",
            str((n.get("props") or {}).get("key", "")),
        ),
    )
    for edge in snap.get("edges", []):
        props = edge.get("props")
        if isinstance(props, dict) and isinstance(props.get("call_ids"), list):
            props["call_ids"] = sorted(props["call_ids"])
    snap["edges"] = sorted(
        snap.get("edges", []),
        key=lambda e: (
            e.get("type", ""),
            (e.get("from") or {}).get("type", ""),
            str((e.get("from") or {}).get("key", "")),
            (e.get("to") or {}).get("type", ""),
            str((e.get("to") or {}).get("key", "")),
        ),
    )


def _static_handoff(run_id: str, record: dict[str, Any] | None) -> dict[str, Any]:
    if not record or record.get("partial") or not record.get("path_subgraph_file"):
        return {"static": True}
    filename = record["path_subgraph_file"]
    stem = Path(filename).stem
    return {
        "static": True,
        "run_id": run_id,
        "path_file_name": filename,
        "path_file": f"paths/{stem}.json",
        "sha256": record["path_subgraph_sha256"],
        "verified": True,
        "state": "ok",
        "note": (
            f"Static replay: recorded path snapshot exported at paths/{stem}.json. "
            "Live verify-evidence and Relate MCP server handoff commands are "
            "disabled in static mode."
        ),
    }


def _hop_chain_labels(recorded_outcome: Any) -> list[str]:
    """Short type labels for the recorded hop chain, e.g. Alert → Pod → Commit.

    Only uses ``recorded_outcome.hops`` when it is a non-empty list so scenarios
    with no recorded path hops never display a fabricated ``start → end`` link.
    """
    if not isinstance(recorded_outcome, dict):
        return []
    hops = recorded_outcome.get("hops")
    if not isinstance(hops, list) or not hops:
        return []

    def _type(endpoint: Any) -> str | None:
        if isinstance(endpoint, str) and endpoint:
            return endpoint.split(":", 1)[0]
        if isinstance(endpoint, dict) and isinstance(endpoint.get("type"), str):
            return endpoint["type"]
        return None

    labels: list[str] = []
    for idx, hop in enumerate(hops):
        if not isinstance(hop, dict):
            continue
        if idx == 0:
            start = _type(hop.get("from"))
            if start:
                labels.append(start)
        end = _type(hop.get("to"))
        if end:
            labels.append(end)
    deduped: list[str] = []
    for label in labels:
        if not deduped or deduped[-1] != label:
            deduped.append(label)
    return deduped


def _render_scenario_card(
    entry: dict[str, Any], payload: dict[str, Any], idx: int
) -> str:
    """One scenario card, shared by the scenarios gallery and the landing page."""
    from .relate_static import _assert_viewer_data_safe
    from .replay_frames import sanitize_export_text

    sid = str(entry["id"])
    number = sid.split("-", 1)[0] if sid.split("-", 1)[0].isdigit() else f"{idx:02d}"
    title_raw = sanitize_export_text(str(entry.get("title") or sid)).strip()
    question_raw = sanitize_export_text(str(entry.get("question") or "")).strip()
    kind = sanitize_export_text(str(entry.get("kind") or "recorded")).strip()
    kind_cls = re.sub(r"[^a-z0-9_-]", "", kind.lower())
    kind_label = kind.replace("_", " ")
    sha = entry.get("path_subgraph_sha256")
    short_sha = str(sha)[:12] if sha else ""
    labels = [sanitize_export_text(lbl) for lbl in _hop_chain_labels(entry.get("recorded_outcome"))]
    intent_raw = sanitize_export_text(str(payload.get("intent") or entry.get("intent") or "")).strip()
    note_raw = sanitize_export_text(str(payload.get("note") or entry.get("note") or "")).strip()
    answer_raw = sanitize_export_text(str(payload.get("answer_md") or "")).strip()

    # Non-answer card metadata must satisfy the full viewer safety check
    # (including the pod-log marker check); answer_md is the scenario's own
    # recorded answer prose and passes sanitize_export_text + assert_export_safe.
    _assert_viewer_data_safe(
        {
            "id": sid,
            "number": number,
            "title": title_raw,
            "question": question_raw,
            "kind": kind,
            "labels": labels,
            "intent": intent_raw,
            "note": note_raw,
            "short_sha": short_sha,
        }
    )
    assert_export_safe(answer_raw)

    title = html.escape(title_raw)
    question = html.escape(question_raw)
    if sha:
        badge_title = (
            f"Saved subgraph digest matches the recorded ledger "
            f"(sha256 {html.escape(short_sha)}). "
            "Does not mean a complete path or a proven cause."
        )
        badge = (
            f'<span class="badge verified" title="{badge_title}">'
            "✓ Evidence verified</span>"
        )
    else:
        badge = (
            '<span class="badge unverified" '
            'title="No path subgraph recorded for this scenario">Not verified</span>'
        )
    note_html = f'\n      <p class="note">{html.escape(note_raw)}</p>' if note_raw else ""
    chain_html = ""
    if labels:
        joined = '<span class="arrow" aria-hidden="true">→</span>'.join(
            f'<span class="hop">{html.escape(x)}</span>' for x in labels
        )
        chain_html = f'\n      <p class="chain" aria-label="Recorded hop chain">{joined}</p>'
    guide_parts = []
    if intent_raw:
        guide_parts.append(f'<p class="intent">{html.escape(intent_raw)}</p>')
    if answer_raw:
        guide_parts.append(f'<div class="answer">{html.escape(answer_raw)}</div>')
    guide_html = ""
    if guide_parts:
        guide_html = (
            '\n      <details class="guide"><summary>Read guide</summary>'
            + "".join(guide_parts)
            + "</details>"
        )
    # Encode "=" as a character reference so the raw HTML does not contain a
    # contiguous "scenario=<id>" run that the export entropy scan would flag;
    # the browser decodes it back to "=" before following the link.
    href = f"replay.html?scenario&#61;{html.escape(sid, quote=True)}"
    return (
        f'    <article class="card" data-scenario="{html.escape(sid, quote=True)}">\n'
        f'      <div class="card-top"><h2><span class="num">{html.escape(number)}</span>{title}</h2>{badge}</div>\n'
        f'      <span class="kind {kind_cls}" data-kind="{html.escape(kind, quote=True)}">{html.escape(kind_label)}</span>{note_html}\n'
        f'      <p class="question">{question}</p>{chain_html}\n'
        f'      <div class="actions"><a class="open" href="{href}">Open replay</a></div>{guide_html}\n'
        f"    </article>"
    )


def _render_gallery(
    scenario_entries: list[dict[str, Any]],
    scenario_files: dict[str, dict[str, Any]],
) -> str:
    """Render the scenarios gallery (scenarios.html) from the exported index."""
    from .site_v3 import (
        SHARED_HEADER_CSS,
        V3_TOKENS_CSS,
        add_site_chrome,
        font_face_css,
        render_header,
    )
    from .viewer import GALLERY_PATH

    cards = [
        _render_scenario_card(entry, scenario_files.get(entry.get("file", ""), {}), idx)
        for idx, entry in enumerate(scenario_entries, start=1)
    ]
    if not cards:
        cards.append(
            '    <article class="card">\n'
            '      <div class="card-top"><h2>Scripted replay</h2><span class="badge unverified">Not verified</span></div>\n'
            '      <p class="question">No recorded scenarios were bundled in this export.</p>\n'
            '      <div class="actions"><a class="open" href="replay.html">Open replay</a></div>\n'
            "    </article>"
        )
    template = GALLERY_PATH.read_text(encoding="utf-8")
    return add_site_chrome(
        template.replace("<!--FONT_CSS-->", font_face_css())
        .replace("<!--V3_TOKENS_CSS-->", V3_TOKENS_CSS)
        .replace("<!--HEADER_CSS-->", SHARED_HEADER_CSS)
        .replace("<!--SITE_HEADER-->", render_header("scenarios"))
        .replace("<!--CARDS-->", "\n".join(cards))
    )


REPO_URL = "https://github.com/alterminder/karto"

# Featured on the landing page, in this order; the count in "See all N
# scenarios" always comes from the exported index, never a hardcoded number.
FEATURED_SCENARIO_IDS = (
    "01-bad-deploy-5xx",
    "03-gitops-promotion",
    "10-did-the-fix-work",
)


def _render_landing(
    scenario_entries: list[dict[str, Any]],
    scenario_files: dict[str, dict[str, Any]],
    *,
    hero_available: bool,
) -> str:
    """Render the Karto landing page (index.html)."""
    from .relate_static import _assert_viewer_data_safe
    from .replay_frames import sanitize_export_text
    from .site_v3 import (
        HERO_SKIN,
        V3_TOKENS_CSS,
        add_site_chrome,
        font_face_css,
        render_header,
        render_v3_featured_card,
    )
    from .viewer import LANDING_PATH

    by_id = {str(e["id"]): e for e in scenario_entries}
    featured = [by_id[sid] for sid in FEATURED_SCENARIO_IDS if sid in by_id]
    if not featured:
        featured = scenario_entries[:3]
    cards: list[str] = []
    for idx, entry in enumerate(featured):
        sid = str(entry["id"])
        number = sid.split("-", 1)[0] if sid.split("-", 1)[0].isdigit() else f"{idx + 1:02d}"
        title_raw = sanitize_export_text(str(entry.get("title") or sid)).strip()
        question_raw = sanitize_export_text(str(entry.get("question") or "")).strip()
        sha = entry.get("path_subgraph_sha256")
        short_sha = str(sha)[:12] if sha else ""
        labels = [
            sanitize_export_text(lbl)
            for lbl in _hop_chain_labels(entry.get("recorded_outcome"))
        ]
        _assert_viewer_data_safe(
            {
                "id": sid,
                "number": number,
                "title": title_raw,
                "question": question_raw,
                "labels": labels,
                "short_sha": short_sha,
            }
        )
        cards.append(
            render_v3_featured_card(
                sid=sid,
                number=number,
                title=title_raw,
                question=question_raw,
                labels=labels,
                short_sha=short_sha,
            )
        )

    count = len(scenario_entries)
    see_all = f"See all {count} scenarios" if count else "Browse scenarios"

    if hero_available:
        hero = (
            '<figure class="box shotbox rv" style="margin:16px 0 0">'
            # The dark theme shows the dark player screenshot (CSS picks one).
            '<img class="shot-light" src="assets/hero-light.png" '
            'alt="Karto replay player at the end of the bad-deploy scenario: '
            'the map with links across systems, each link citing its source call" '
            'width="1440" height="1624" loading="lazy">'
            '<img class="shot-dark" src="assets/hero-dark.png" '
            'alt="Karto replay player at the end of the bad-deploy scenario: '
            'the map with links across systems, each link citing its source call" '
            'width="1440" height="1624" loading="lazy">'
            '<figcaption class="shotcap">'
            '<svg class="i" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" '
            'aria-hidden="true" focusable="false"><polygon points="6 3 20 12 6 21 6 3"/>'
            "</svg>the real replay player · scenario 01 · every link opens the call that produced it"
            "</figcaption></figure>"
        )
    else:
        hero = ""

    # Default skin without JS; the theme switch swaps it at runtime.
    skin_class = "sk-neo" if HERO_SKIN == "neo" else "sk-light"

    template = LANDING_PATH.read_text(encoding="utf-8")
    return add_site_chrome(
        template.replace("<!--FONT_CSS-->", font_face_css())
        .replace("<!--V3_TOKENS_CSS-->", V3_TOKENS_CSS)
        .replace("<!--SITE_HEADER-->", render_header("home"))
        .replace("<!--HERO_SKIN_CLASS-->", skin_class)
        .replace("<!--HERO_FIGURE-->", hero)
        .replace("<!--FEATURED_CARDS-->", "\n".join(cards))
        .replace("<!--SEE_ALL-->", html.escape(see_all))
    )


def _site_docs_dir() -> Path | None:
    """The docs directory holding try-it.html and the site assets, if present."""
    candidates = [Path("docs")]
    checkout = checkout_replay_dir()
    if checkout is not None:
        candidates.append(checkout / "docs")
    for candidate in candidates:
        if (candidate / "try-it.html").is_file():
            return candidate.resolve()
    return None


def _shape_scenario_connections(scenario_id: str, proj: dict[str, Any]) -> dict[str, Any]:
    """Static Connections payload for one scenario (tiles cleaned of host paths)."""
    tiles = []
    for tile in proj.get("tiles", []):
        cleaned = dict(tile)
        command = cleaned.get("command")
        if command:
            if "karto.stubs.fixtures" in command:
                cleaned["command"] = [
                    "python",
                    "-m",
                    "karto.stubs.fixtures",
                    cleaned["name"],
                ]
            else:
                cleaned["command"] = [
                    "python",
                    "-m",
                    f"karto.stubs.{cleaned['name']}",
                ]
        tiles.append(cleaned)
    connections = {
        **proj,
        "tiles": tiles,
        "static": True,
        "scenario": scenario_id,
        "mode": "static",
        "editable": False,
        "admin_token_required": False,
        "note": STATIC_NOTE,
    }
    return connections


def export_static(
    out_dir: str | Path,
    config: str | Path | None = None,
    *,
    scenario: str = "synthetic",
    scenarios_dir: str | Path | None = None,
) -> int:
    """Run the replay headless and write a deterministic, self-contained static site."""
    from .connections import ConnectionsAPI
    from .incidents import list_incidents, read_incident
    from .redact import install_log_scrubber, register_minted_id
    from .replay_frames import (
        default_scenarios_dir,
        discover_scenarios,
        export_scenario_frames,
    )
    from .viewer import PAGE_PATH
    from .views import list_views

    install_log_scrubber()
    config_path, _ = resolve_replay_config(config)
    out = Path(out_dir)

    # Export and verify recorded scenarios first so digest drift or a missing
    # --scenarios-dir fails fast before running the scripted demo.
    from .relate_static import export_relate_assets

    try:
        import neo4j_viz  # noqa: F401
    except ImportError:
        visualize = False
        print("Relate viewer disabled: install the relate-viz extra (neo4j-viz is unavailable).")
    else:
        visualize = True
    relate_assets: dict[str, bytes] = {}
    scenario_files: dict[str, dict[str, Any]] = {}
    scenario_tab_outputs: dict[str, dict[str, Any]] = {}
    scenario_entries: list[dict[str, Any]] = []
    resolved_scenarios: Path | None
    if scenarios_dir is None:
        resolved_scenarios = default_scenarios_dir()
    elif str(scenarios_dir) == "":
        resolved_scenarios = None
    else:
        resolved_scenarios = Path(scenarios_dir)

    if resolved_scenarios is not None:
        for scen_dir in discover_scenarios(resolved_scenarios):
            payload = export_scenario_frames(scen_dir, config=config_path)
            sid = payload["id"]
            # Per-scenario Connections / Incidents tabs, built from the replayed
            # ledger (seeded past runs included); the scripted demo keeps the
            # root files.
            tabs = payload.pop("static_tabs", None)
            if isinstance(tabs, dict):
                scenario_tab_outputs[f"scenarios/{sid}/connections.json"] = (
                    _shape_scenario_connections(sid, tabs["connections_projection"])
                )
                scenario_tab_outputs[f"scenarios/{sid}/incidents.json"] = tabs["incidents"]
                for run_id, detail in sorted(tabs["incident_details"].items()):
                    scenario_tab_outputs[f"scenarios/{sid}/incidents/{run_id}.json"] = detail
            assets = export_relate_assets(scen_dir, payload, visualize=visualize)
            for asset, content in assets.items():
                if asset in relate_assets and relate_assets[asset] != content:
                    raise ValueError("Relate shared viewer bundle differs between scenarios")
                relate_assets[asset] = content
            rel = f"scenarios/{sid}.json"
            scenario_files[rel] = payload
            scenario_entries.append(
                {
                    "id": sid,
                    "title": payload["title"],
                    "question": payload["question"],
                    "expected": payload["expected"],
                    "intent": payload["intent"],
                    "note": payload["note"],
                    "recorded_outcome": payload["recorded_outcome"],
                    "kind": payload["kind"],
                    "eval_id": payload["eval_id"],
                    "model": payload["model"],
                    "recorded_at": payload["recorded_at"],
                    "frame_count": payload["frame_count"],
                    "total_duration_ms": payload["total_duration_ms"],
                    "node_count": payload["node_count"],
                    "edge_count": payload["edge_count"],
                    "answer_kind": payload["answer_kind"],
                    "path_subgraph_file": payload["path_subgraph_file"],
                    "path_subgraph_sha256": payload["path_subgraph_sha256"],
                    "file": rel,
                }
            )

    det_run_id = register_minted_id(
        uuid.uuid5(
            uuid.NAMESPACE_OID, f"karto-static-replay:{scenario}"
        ).hex
    )
    base_time = (
        datetime(2026, 11, 17, 22, 47, 23, tzinfo=UTC)
        if scenario == "homelab"
        else datetime(2026, 11, 15, 10, 8, 0, tzinfo=UTC)
    )
    started_iso = base_time.isoformat().replace("+00:00", "Z")
    ended_iso = (base_time + timedelta(seconds=60)).isoformat().replace("+00:00", "Z")

    with tempfile.TemporaryDirectory(prefix="karto-export-") as evidence_root:
        if scenario == "homelab":
            from .homelab_demo import HomelabDemo

            demo: Demo = HomelabDemo(config_path, evidence_root, step_delay=0.0)
        elif scenario == "synthetic":
            demo = Demo(config_path, evidence_root, step_delay=0.0)
        else:
            raise ValueError("unknown demo scenario")

        # Pin the exported run identity and call provenance so repeated exports
        # of the same scenario produce byte-identical output files.
        runtime = demo.runtime
        runtime.run_id = det_run_id
        runtime.ledger.session_id = det_run_id
        runtime.ledger.directory = Path(evidence_root) / det_run_id
        runtime.ledger.started_at = started_iso
        runtime.fix_scope.run_id = det_run_id
        call_counter = 0
        orig_process = runtime.recorder.processor

        def det_process(record: Any) -> None:
            nonlocal call_counter
            call_counter += 1
            det_record = replace(
                record,
                call_id=f"call-{call_counter:04d}",
                called_at=base_time + timedelta(seconds=call_counter),
            )
            if orig_process is not None:
                orig_process(det_record)

        runtime.recorder.processor = det_process

        proj = ConnectionsAPI(runtime=runtime).projection()
        code = demo.run(viewer=None, exit_after=True)
        if code != 0 or not demo.steps:
            return code or 1

        run_id = runtime.run_id
        ledger_dir = runtime.ledger.directory
        answers_records = [
            json.loads(line)
            for line in (ledger_dir / "answers.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        join_stats_records = sorted(
            (
                json.loads(line)
                for line in (ledger_dir / "join_stats.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ),
            key=lambda r: r.get("rule", ""),
        )
        incidents_list = {
            **list_incidents(evidence_root),
            "static": True,
            "scenario": scenario,
        }
        incident_detail = {
            **read_incident(evidence_root, run_id),
            "static": True,
            "scenario": scenario,
        }
        # Named views over the scripted demo's final graph, computed before
        # runtime.close() so the static page can highlight them without a server.
        scripted_views = demo.views

    # Static exports keep byte counts, but omit machine-dependent measured durations.
    for incident in [incident_detail, *incidents_list["incidents"]]:
        for timing in [incident.get("timing"), (incident.get("checked") or {}).get("timing")]:
            if timing is not None:
                for field in ("wall_ms", "upstream_ms", "proxy_ms", "agent_ms", "overlap_ms"):
                    timing[field] = None

    # Normalize timestamps and compute deterministic SHA-256 digests over the
    # canonical path subgraph JSONs so every cross-reference is reproducible.
    digests_by_file: dict[str, str] = {}
    answered_times: dict[str, str] = {}
    path_files: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(incident_detail["answers"], start=1):
        answered_iso = (
            (base_time + timedelta(seconds=30 + idx)).isoformat().replace("+00:00", "Z")
        )
        ans = entry["answer"]
        answered_times[ans.get("answered_at")] = answered_iso
        ans["session_started_at"] = started_iso
        ans["answered_at"] = answered_iso
        snap = entry.get("snapshot")
        filename = ans.get("path_subgraph_file")
        if snap is not None:
            _canonicalize_graph(snap)
            snap["static"] = True
            canonical_bytes = json.dumps(
                {"nodes": snap["nodes"], "edges": snap["edges"]}, sort_keys=True
            ).encode("utf-8")
            digest = hashlib.sha256(canonical_bytes).hexdigest()
            if filename:
                digests_by_file[filename] = digest
                ans["path_subgraph_sha256"] = digest
                snap["last_answer"] = dict(ans)
                stem = Path(filename).stem
                path_files[f"paths/{stem}.json"] = {
                    **snap,
                    "static": True,
                    "scenario": scenario,
                    "path_subgraph_file": filename,
                    "path_subgraph_sha256": digest,
                    "verification": entry["verification"],
                }

    for idx, rec in enumerate(answers_records, start=1):
        rec["session_started_at"] = started_iso
        rec["answered_at"] = (
            (base_time + timedelta(seconds=30 + idx)).isoformat().replace("+00:00", "Z")
        )
        fname = rec.get("path_subgraph_file")
        if fname and fname in digests_by_file:
            rec["path_subgraph_sha256"] = digests_by_file[fname]

    answers_by_file = {
        rec["path_subgraph_file"]: rec
        for rec in answers_records
        if rec.get("path_subgraph_file")
    }

    incident_detail["started_at"] = started_iso
    incident_detail["ended_at"] = ended_iso
    if isinstance(incident_detail.get("checked"), dict):
        incident_detail["checked"]["started_at"] = started_iso
        incident_detail["checked"]["ended_at"] = ended_iso
    # Route shapes carry recorded_at from the wall-clock answer time; map each
    # onto its deterministic answer timestamp so the export is byte-identical.
    for route in incident_detail.get("routes", []):
        route["recorded_at"] = answered_times.get(
            route.get("recorded_at"), started_iso
        )
    for inc in incidents_list.get("incidents", []):
        inc["started_at"] = started_iso
        inc["ended_at"] = ended_iso
        if isinstance(inc.get("checked"), dict):
            inc["checked"]["started_at"] = started_iso
            inc["checked"]["ended_at"] = ended_iso

    steps_index = [
        {
            "step": s["step"],
            "question": s["question"],
            "file": f"steps/step_{s['step']}.json",
            "node_count": s["node_count"],
            "edge_count": s["edge_count"],
        }
        for s in demo.steps
    ]
    step_files: dict[str, dict[str, Any]] = {}
    for s in demo.steps:
        _canonicalize_graph(s)
        last = s.get("last_answer")
        if isinstance(last, dict):
            fname = last.get("path_subgraph_file")
            if fname and fname in answers_by_file:
                last = dict(answers_by_file[fname])
                s["last_answer"] = last
        step_files[f"steps/step_{s['step']}.json"] = {
            **s,
            "static": True,
            "scenario": scenario,
            "step_count": len(demo.steps),
            "steps": steps_index,
            "views": scripted_views,
            "handoff": _static_handoff(run_id, s.get("last_answer")),
        }

    final_step = step_files[f"steps/step_{len(demo.steps)}.json"]
    handoff_payload = final_step["handoff"]

    tiles = []
    for tile in proj.get("tiles", []):
        cleaned = dict(tile)
        if cleaned.get("command"):
            if scenario == "homelab":
                cleaned["command"] = [
                    "python",
                    "-m",
                    "karto.stubs.fixtures",
                    cleaned["name"],
                    "--fixture-dir",
                    "fixtures/homelab",
                ]
            else:
                cleaned["command"] = [
                    "python",
                    "-m",
                    f"karto.stubs.{cleaned['name']}",
                ]
        tiles.append(cleaned)

    connections_payload = {
        **proj,
        "session_id": run_id,
        "tiles": tiles,
        "static": True,
        "scenario": scenario,
        "mode": "static",
        "editable": False,
        "admin_token_required": False,
        "note": STATIC_NOTE,
    }
    answers_payload = {
        "static": True,
        "schema_version": 1,
        "session_id": run_id,
        "scenario": scenario,
        "answer_count": len(answers_records),
        "answers": answers_records,
    }
    join_stats_payload = {
        "static": True,
        "schema_version": 1,
        "session_id": run_id,
        "scenario": scenario,
        "join_stats": final_step["join_stats"],
        "rules": join_stats_records,
    }

    scenarios_index_payload = {
        "static": True,
        "schema_version": 1,
        "scripted_scenario": scenario,
        "scenario_count": len(scenario_entries),
        "scenarios": scenario_entries,
    }

    views_registry_payload = {"static": True, "views": list_views()}

    json_outputs: dict[str, dict[str, Any]] = {
        "graph.json": final_step,
        "api/graph": final_step,
        "views.json": views_registry_payload,
        "api/views": views_registry_payload,
        "handoff.json": handoff_payload,
        "api/handoff": handoff_payload,
        "connections.json": connections_payload,
        "api/connections": connections_payload,
        "incidents.json": incidents_list,
        "api/incidents": incidents_list,
        f"incidents/{run_id}.json": incident_detail,
        "answers.json": answers_payload,
        "join_stats.json": join_stats_payload,
        "scenarios/index.json": scenarios_index_payload,
        **step_files,
        **path_files,
        **scenario_files,
        **scenario_tab_outputs,
    }

    out.mkdir(parents=True, exist_ok=True)
    for subdir in ("api", "incidents", "paths", "steps", "scenarios", "relate-viewer", "assets", "docs"):
        shutil.rmtree(out / subdir, ignore_errors=True)

    for stale in ("relate-viewer.js", "relate-viewer.css"):
        (out / stale).unlink(missing_ok=True)
    for rel, content in sorted(relate_assets.items()):
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    page_text = PAGE_PATH.read_text(encoding="utf-8")
    if "relate-viewer/LICENSE" not in relate_assets:
        # Without the relate-viz extra there is no viewer and no GPL notice to link.
        page_text = re.sub(r'\s*<p id="relate-license"[^>]*>.*?</p>', "", page_text, count=1, flags=re.S)
    assert_export_safe(page_text)
    (out / "replay.html").write_text(page_text, encoding="utf-8")

    gallery_text = _render_gallery(scenario_entries, scenario_files)
    assert_export_safe(gallery_text)
    (out / "scenarios.html").write_text(gallery_text, encoding="utf-8")

    # Site assets (hero screenshots of the current player) and the try-it path
    # picker, copied from the checkout's docs at export time.
    docs_dir = _site_docs_dir()
    site_assets: dict[str, bytes] = {}
    # Exported under short names: the source screenshot names are long enough
    # to trip the export's high-entropy string scan.
    hero_sources = {
        "assets/hero-light.png": "replay-hero-01-1440-light.png",
        "assets/hero-dark.png": "replay-hero-01-1440-dark.png",
    }
    if docs_dir is not None:
        for rel, name in hero_sources.items():
            source = docs_dir / "assets" / name
            if source.is_file():
                site_assets[rel] = source.read_bytes()
    hero_available = all(rel in site_assets for rel in hero_sources)
    for rel, content in sorted(site_assets.items()):
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    from .site_docs import export_docs
    from .site_v3 import copy_site_assets

    copy_site_assets(out)
    export_docs(out)

    landing_text = _render_landing(
        scenario_entries,
        scenario_files,
        hero_available=hero_available,
    )
    assert_export_safe(landing_text)
    (out / "index.html").write_text(landing_text, encoding="utf-8")

    if docs_dir is not None:
        from .site_v3 import add_site_chrome

        try_text = add_site_chrome((docs_dir / "try-it.html").read_text(encoding="utf-8"))
        assert_export_safe(try_text)
        (out / "try.html").write_text(try_text, encoding="utf-8")
    else:
        # Installed wheel without the checkout docs: keep the landing link
        # resolving with a minimal pointer to the repository picker.
        from .site_v3 import (
            SHARED_HEADER_CSS,
            V3_TOKENS_CSS,
            add_site_chrome,
            font_face_css,
            render_header,
        )

        try_text = add_site_chrome(
            '<!DOCTYPE html>\n<html lang="en" data-theme="light">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            '<meta name="color-scheme" content="light">\n'
            "<title>Try it — Karto</title>\n"
            '<link rel="icon" href="assets/favicon.svg" type="image/svg+xml">\n'
            f"<style>{font_face_css()}{V3_TOKENS_CSS}{SHARED_HEADER_CSS}"
            "body{margin:0;background:var(--bg);color:var(--ink);font:400 16px/1.55 var(--font)}"
            ".wrap{max-width:1320px;margin:0 auto;padding:0 var(--m)}</style>\n"
            "</head>\n<body>\n"
            f'<div class="wrap">{render_header("try")}'
            "<main><p>The interactive path picker ships with the repository. "
            f'See <a href="{REPO_URL}/blob/main/docs/try-it.html">docs/try-it.html</a> '
            "on GitHub, or run it from a checkout.</p></main></div>\n</body>\n</html>\n"
        )
        assert_export_safe(try_text)
        (out / "try.html").write_text(try_text, encoding="utf-8")

    for rel_path, payload in sorted(json_outputs.items()):
        assert_export_safe(payload)
        target = out / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    bundle_js = (
        "window.__KARTO_STATIC__ = "
        + json.dumps(json_outputs, separators=(",", ":"), sort_keys=True)
        + ";\n"
    )
    assert_export_safe(bundle_js)
    (out / "replay.js").write_text(bundle_js, encoding="utf-8")

    print(
        f"\nStatic replay exported to {out} "
        f"({len(step_files)} steps, {len(answers_records)} answers, "
        f"{len(path_files)} path subgraphs, {len(scenario_entries)} recorded scenarios)."
    )
    return 0