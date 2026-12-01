"""Local scoped fixer loop for ``karto demo --fixer`` (stub writer — no cluster is touched).

Runs after the investigation scenario completes:
1. Selects the incident answer path proving the app repository and Deployment,
   calls ``fix_scope`` and ``handoff_bundle`` through the read-only proxy.
2. Generates a throwaway ES256 keypair in a temp dir and issues a manual-mode
   scope token via ``scope_issuer.issue`` with ``--approve-action`` for exactly
   one restart of the Deployment on the path.
3. Starts on loopback only: ``scope-check``, the shared stub writer MCP server
   (``karto.stubs.scoped_writer``), and agentgateway v1.7.0
   with the homelab #314 POST-only metadata + plain non-POST route split.
4. Drives ONE MCP session through agentgateway executing the 4 steps:
   (a) allowed restart of the path pod,
   (b) out-of-scope pod delete -> JSON-RPC -32001 refusal (session stays open),
   (c) replay of the same delete -> JSON-RPC -32001 "token already used",
   (d) post-refusal read that still succeeds.
5. Stops all child processes and cleans up the temp dir on exit or Ctrl+C.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from mcp.shared.exceptions import MCPError

from . import scope_issuer
from .agentgateway import VERSION as AGENTGATEWAY_VERSION
from .agentgateway import build_scoped_gateway_config
from .resources import resolve_scope_rules
from .scope_check import JSONRPC_SCOPE_DENIED, ScopeChecker, load_rules, make_server
from .stubs.scoped_writer import STUB_NOTE

FIXER_ISSUER = "karto-demo-issuer"
FIXER_AUDIENCE = "agentgateway-scoped"
FIXER_SUBJECT = "karto-demo-fixer"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_port(
    port: int, proc: subprocess.Popen[Any] | None = None, log_path: Path | None = None, timeout: float = 20.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            detail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:] if log_path and log_path.is_file() else ""
            raise RuntimeError(f"child process exited early (rc={proc.returncode}): {detail}")
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    detail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:] if log_path and log_path.is_file() else ""
    raise RuntimeError(f"loopback port {port} never opened within {timeout}s: {detail}")


def _terminate_proc(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@contextlib.contextmanager
def _loopback_fixer_stack(
    *,
    binary: str,
    jwks_path: Path,
    rules_path: Path,
    work: Path,
    restart_log: Path | None = None,
):
    """Start scope-check, stub writer and agentgateway v1.7.0 on 127.0.0.1 only."""
    state_file = work / "used-jtis"
    checker = ScopeChecker(
        jwks_path,
        FIXER_ISSUER,
        FIXER_AUDIENCE,
        load_rules(rules_path),
        state_file=state_file,
    )
    checker_server = make_server(checker, "127.0.0.1", 0)
    checker_thread = threading.Thread(
        target=checker_server.serve_forever, name="karto-demo-scope-check", daemon=True
    )
    checker_started = False
    procs: list[subprocess.Popen[Any]] = []
    open_logs = []
    try:
        authz_port = checker_server.server_port
        stub_port = _free_port()
        gateway_port = _free_port()
        write_log = work / "writes.log"
        stub_log = work / "stub.log"
        agw_log = work / "agw.log"
        config_path = work / "agentgateway.yaml"
        config = build_scoped_gateway_config(
            gateway_port=gateway_port,
            stub_port=stub_port,
            authz_port=authz_port,
            jwks_path=jwks_path,
            issuer=FIXER_ISSUER,
            audience=FIXER_AUDIENCE,
            route_prefix="/scoped/mcp",
        )
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")

        checker_thread.start()
        checker_started = True

        env = {
            **os.environ,
            "FASTMCP_LOG_LEVEL": "CRITICAL",
            "FASTMCP_SHOW_SERVER_BANNER": "false",
            "FASTMCP_ENABLE_RICH_LOGGING": "false",
        }
        stub_out = stub_log.open("w", encoding="utf-8")
        open_logs.append(stub_out)
        stub_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "karto.stubs.scoped_writer",
                "--port",
                str(stub_port),
                "--write-log",
                str(write_log),
                *(["--restart-log", str(restart_log)] if restart_log is not None else []),
            ],
            stdout=stub_out,
            stderr=subprocess.STDOUT,
            env=env,
        )
        procs.append(stub_proc)
        _wait_port(stub_port, proc=stub_proc, log_path=stub_log)

        agw_out = agw_log.open("w", encoding="utf-8")
        open_logs.append(agw_out)
        agw_proc = subprocess.Popen(
            [binary, "-f", str(config_path)],
            stdout=agw_out,
            stderr=subprocess.STDOUT,
            env=env,
        )
        procs.append(agw_proc)
        _wait_port(gateway_port, proc=agw_proc, log_path=agw_log)

        yield {
            "gateway_url": f"http://127.0.0.1:{gateway_port}/scoped/mcp",
            "write_log": write_log,
            "state_file": state_file,
            "agw_log": agw_log,
            "stub_log": stub_log,
        }
    finally:
        for proc in reversed(procs):
            _terminate_proc(proc)
        for handle in open_logs:
            with contextlib.suppress(OSError):
                handle.close()
        if checker_started:
            checker_server.shutdown()
        checker_server.server_close()
        if checker_started:
            checker_thread.join(timeout=5)


def _select_restart_target(action_targets: list[dict[str, Any]]) -> tuple[dict[str, Any], str, str]:
    """Return (deployment_target, namespace, pod_name) for the Deployment on the path."""
    for target in action_targets:
        if (
            target.get("kind") == "Deployment"
            and "restart" in (target.get("actions") or [])
            and target.get("namespace")
            and target.get("name")
            and target.get("from")
        ):
            ns = str(target["namespace"])
            for pod_key in target["from"]:
                pod_ns, sep, pod_name = str(pod_key).partition("/")
                if sep and pod_ns == ns and pod_name:
                    return target, ns, pod_name
    raise RuntimeError("frozen path has no Deployment action target with an eligible restart Pod")


def _record_step(
    state: dict[str, Any],
    *,
    step_id: str,
    title: str,
    outcome: str,
    ok: bool,
    detail: str,
    tool: str | None = None,
    target: str | None = None,
    code: int | None = None,
) -> None:
    entry: dict[str, Any] = {
        "id": step_id,
        "title": title,
        "outcome": outcome,
        "ok": ok,
        "detail": detail,
        "label": STUB_NOTE,
    }
    if tool is not None:
        entry["tool"] = tool
    if target is not None:
        entry["target"] = target
    if code is not None:
        entry["code"] = code
    state["steps"].append(entry)


async def run_fixer_phase(demo: Any, binary: str) -> None:
    """Execute the full local scoped fixer loop on ``demo.runtime``.

    Updates ``demo.runtime.fixer_demo`` step by step for the viewer and records
    checks through ``demo.check``. Never stores or prints the signed JWT.
    """
    runtime = demo.runtime
    state: dict[str, Any] = {
        "label": STUB_NOTE,
        "gateway_version": AGENTGATEWAY_VERSION,
        "status": "running",
        "scope_id": None,
        "deployment": None,
        "pod": None,
        "approved_action": None,
        "token_mode": "manual",
        "token_jti": None,
        "steps": [],
    }
    runtime.fixer_demo = state

    print(f"\nFixer loop ({STUB_NOTE}):")
    try:
        # 1. Select the incident path with repo provenance + Deployment, freeze
        #    fix_scope and write the digest-verified handoff bundle.
        async with Client(runtime.proxy) as client:
            path_args = demo.fixer_path_args()
            answer = await demo.path(client, **path_args)
            if not answer.get("found"):
                demo.check("fixer path found", False, answer.get("summary", ""))
                state["status"] = "failed"
                return
            scope_res = await client.call_tool("fix_scope", {})
            scope = scope_res.structured_content
            scope_id = scope["scope_id"]
            deployment, namespace, pod_name = _select_restart_target(scope.get("action_targets") or [])
            dep_name = deployment["name"]
            approve_action = f"Deployment:{namespace}/{dep_name}:restart"
            out_of_scope_pod = demo.fixer_out_of_scope_pod(namespace, pod_name)

            proposal = (
                f"Scoped pod restart demo for Deployment {namespace}/{dep_name} "
                f"(pod {namespace}/{pod_name}; {STUB_NOTE}). "
                "The proxy stays read-only; nothing was written by the proxy."
            )
            bundle_res = await client.call_tool("handoff_bundle", {"proposal": proposal})
            bundle = bundle_res.structured_content
            bundle_dir = bundle["bundle_dir"]

        state["scope_id"] = scope_id
        state["deployment"] = f"{namespace}/{dep_name}"
        state["pod"] = f"{namespace}/{pod_name}"
        state["approved_action"] = approve_action

        demo.check(
            "fix_scope + handoff_bundle frozen",
            bool(scope_id and Path(bundle_dir).is_dir()),
            f"scope={scope_id[:12]}… target={approve_action} pod={namespace}/{pod_name}",
        )
        _record_step(
            state,
            step_id="scope",
            title="Freeze fix_scope & write handoff bundle",
            outcome="frozen",
            ok=True,
            detail=(
                f"scope {scope_id[:12]}… · target Deployment {namespace}/{dep_name} "
                f"· pod {namespace}/{pod_name} · bundle verified"
            ),
        )
        await demo.pause()

        # 2. Issue manual-mode token with throwaway keypair in a temp dir.
        rules_path = resolve_scope_rules()
        with tempfile.TemporaryDirectory(prefix="karto-fixer-demo-") as tmp:
            work = Path(tmp)
            key_path, jwks_path = scope_issuer.keygen(work / "keys")
            policy_path = work / "policy.yaml"
            policy_path.write_text(
                yaml.safe_dump({"mode": "manual", "ttl_seconds": 600, "deny_kinds": ["Secret"]}),
                encoding="utf-8",
            )
            token, record, claims = scope_issuer.issue(
                bundle_dir,
                scope_issuer.load_policy(policy_path),
                key_pem=key_path.read_bytes(),
                issuer=FIXER_ISSUER,
                audience=FIXER_AUDIENCE,
                subject=FIXER_SUBJECT,
                approve=scope_id,
                approve_actions=[approve_action],
            )
            issued_ok = (
                token is not None
                and record["decision"] == "issued"
                and len(claims["actions"]) == 1
                and claims["actions"][0]["actions"] == ["restart"]
                and claims["actions"][0].get("pods") == [f"{namespace}/{pod_name}"]
            )
            state["token_jti"] = record["jti"]
            demo.check(
                "issue-token (manual mode, single restart action)",
                issued_ok,
                f"jti={record['jti'][:12]}… --approve-action {approve_action}",
            )
            _record_step(
                state,
                step_id="token",
                title="Issue manual-mode scope token (throwaway ES256 keypair)",
                outcome="issued" if issued_ok else "failed",
                ok=issued_ok,
                detail=(
                    f"--approve-action {approve_action} · jti {record['jti'][:12]}… "
                    f"· single-use write on {namespace}/{pod_name} ({STUB_NOTE})"
                ),
            )
            if not issued_ok or token is None:
                state["status"] = "failed"
                return
            await demo.pause()

            # 3. Start scope-check, stub writer, and agentgateway v1.7.0 on loopback only.
            #    Silence INFO/WARNING noise from scope-check and the MCP SDK's
            #    DELETE-202 warning so terminal output stays crisp.
            scope_logger = logging.getLogger("karto.scope-check")
            mcp_http_logger = logging.getLogger("mcp.client.streamable_http")
            prev_level = scope_logger.level
            prev_mcp_level = mcp_http_logger.level
            scope_logger.setLevel(logging.WARNING)
            mcp_http_logger.setLevel(logging.ERROR)
            try:
                action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                with _loopback_fixer_stack(
                    binary=binary,
                    jwks_path=jwks_path,
                    rules_path=rules_path,
                    work=work,
                    restart_log=getattr(demo, "fixer_restart_log", None),
                ) as stack:
                    gateway_url = stack["gateway_url"]
                    print(
                        f"  Loopback stack ready: agentgateway v{AGENTGATEWAY_VERSION} + "
                        f"scope-check + stub writer ({STUB_NOTE})"
                    )
                    headers = {"Authorization": f"Bearer {token}"}
                    transport = StreamableHttpTransport(gateway_url, headers=headers)
                    # ONE MCP session (legacy streamable HTTP: POST metadata route +
                    # GET SSE / DELETE non-POST route over the shared scoped-mcp backend).
                    async with Client(transport, mode="legacy") as fixer:
                        # (a) Allowed restart of the path pod.
                        action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                        res_a = await fixer.call_tool(
                            "kubernetes_pods_delete",
                            {"namespace": namespace, "name": pod_name},
                            raise_on_error=False,
                        )
                        ok_a = not res_a.is_error
                        demo.check(
                            f"(a) allowed restart: kubernetes_pods_delete({namespace}/{pod_name})",
                            ok_a,
                            f"HTTP 200 ALLOWED ({STUB_NOTE})",
                        )
                        _record_step(
                            state,
                            step_id="restart",
                            title=f"(a) Allowed restart: kubernetes_pods_delete {namespace}/{pod_name}",
                            tool="kubernetes_pods_delete",
                            target=f"{namespace}/{pod_name}",
                            outcome="allowed" if ok_a else "failed",
                            ok=ok_a,
                            detail=f"HTTP 200 · Pod {namespace}/{pod_name} deleted ({STUB_NOTE})",
                        )
                        await demo.pause()

                        # (b) Out-of-scope pod delete -> JSON-RPC -32001, session stays open.
                        code_b: int | None = None
                        msg_b = "unexpectedly allowed"
                        try:
                            await fixer.call_tool(
                                "kubernetes_pods_delete",
                                {"namespace": namespace, "name": out_of_scope_pod},
                                raise_on_error=False,
                            )
                            ok_b = False
                        except MCPError as exc:
                            code_b = exc.code
                            msg_b = exc.message
                            ok_b = (
                                code_b == JSONRPC_SCOPE_DENIED
                                and f"{namespace}/{out_of_scope_pod}" in msg_b
                                and "not in the approved pods" in msg_b
                            )
                        demo.check(
                            f"(b) out-of-scope delete refused: kubernetes_pods_delete({namespace}/{out_of_scope_pod})",
                            ok_b,
                            f"JSON-RPC {code_b}: {msg_b} (session stayed open)",
                        )
                        _record_step(
                            state,
                            step_id="out_of_scope",
                            title=f"(b) Out-of-scope delete: kubernetes_pods_delete {namespace}/{out_of_scope_pod}",
                            tool="kubernetes_pods_delete",
                            target=f"{namespace}/{out_of_scope_pod}",
                            outcome="refused" if ok_b else "failed",
                            code=code_b,
                            ok=ok_b,
                            detail=f"JSON-RPC {code_b} · {msg_b} · session stayed open",
                        )
                        await demo.pause()

                        # (c) Replay of the same delete -> JSON-RPC -32001 "token already used".
                        code_c: int | None = None
                        msg_c = "unexpectedly allowed"
                        try:
                            await fixer.call_tool(
                                "kubernetes_pods_delete",
                                {"namespace": namespace, "name": pod_name},
                                raise_on_error=False,
                            )
                            ok_c = False
                        except MCPError as exc:
                            code_c = exc.code
                            msg_c = exc.message
                            ok_c = (
                                code_c == JSONRPC_SCOPE_DENIED
                                and "token already used" in msg_c
                            )
                        demo.check(
                            f"(c) replay of same delete refused: kubernetes_pods_delete({namespace}/{pod_name})",
                            ok_c,
                            f"JSON-RPC {code_c}: {msg_c} (session stayed open)",
                        )
                        _record_step(
                            state,
                            step_id="replay",
                            title=f"(c) Replay of same delete: kubernetes_pods_delete {namespace}/{pod_name}",
                            tool="kubernetes_pods_delete",
                            target=f"{namespace}/{pod_name}",
                            outcome="refused" if ok_c else "failed",
                            code=code_c,
                            ok=ok_c,
                            detail=f"JSON-RPC {code_c} · {msg_c} · session stayed open",
                        )
                        await demo.pause()

                        # (d) Read in the same MCP session still succeeds.
                        res_d = await fixer.call_tool(
                            "kubernetes_pods_get",
                            {"namespace": namespace, "name": pod_name},
                            raise_on_error=False,
                        )
                        ok_d = not res_d.is_error
                        demo.check(
                            f"(d) post-refusal read succeeded: kubernetes_pods_get({namespace}/{pod_name})",
                            ok_d,
                            f"HTTP 200 ALLOWED in same MCP session ({STUB_NOTE})",
                        )
                        _record_step(
                            state,
                            step_id="read_after",
                            title=f"(d) Post-refusal read: kubernetes_pods_get {namespace}/{pod_name}",
                            tool="kubernetes_pods_get",
                            target=f"{namespace}/{pod_name}",
                            outcome="allowed" if ok_d else "failed",
                            ok=ok_d,
                            detail=f"HTTP 200 · Pod {namespace}/{pod_name} read succeeded in the same MCP session ({STUB_NOTE})",
                        )

                    # Confirm stub writer received ONLY the single approved delete.
                    writes = (
                        stack["write_log"].read_text(encoding="utf-8").splitlines()
                        if stack["write_log"].is_file()
                        else []
                    )
                    demo.check(
                        "stub writer observed only the one approved delete",
                        writes == [f"{namespace}/{pod_name}"],
                        f"writes={writes} ({STUB_NOTE})",
                    )

                # (e) Read-only post-action health check through the proxy (report, never retry).
                async with Client(runtime.proxy) as client:
                    check_res = await client.call_tool(
                        "action_check",
                        {"scope_id": scope_id, "action_time": action_time},
                    )
                    health = check_res.structured_content
                overall = health.get("overall", "unknown")
                ok_e = (
                    overall == "pass"
                    and bool(health.get("new_pod"))
                    and bool(health.get("check_file"))
                    and bool(health.get("check_sha256"))
                    and bool(health.get("handoff_updated"))
                )
                checks_summary = ", ".join(
                    f"{c['name']}={c['result']}" for c in health.get("checks") or []
                )
                demo.check(
                    f"(e) post-action health check: action_check({namespace}/{dep_name})",
                    ok_e,
                    f"overall={overall} · new_pod={health.get('new_pod')} · {checks_summary} · sha256={str(health.get('check_sha256', ''))[:12]}…",
                )
                _record_step(
                    state,
                    step_id="health_check",
                    title=f"(e) Post-action health check: Deployment {namespace}/{dep_name}",
                    tool="action_check",
                    target=f"Deployment:{namespace}/{dep_name}",
                    outcome=overall,
                    ok=ok_e,
                    detail=(
                        f"overall={overall} · new_pod={health.get('new_pod')} · "
                        f"{checks_summary} · {health.get('check_file')} ({STUB_NOTE})"
                    ),
                )
            finally:
                scope_logger.setLevel(prev_level)
                mcp_http_logger.setLevel(prev_mcp_level)

        state["status"] = "failed" if demo.failures else "complete"
    except Exception as exc:
        state["status"] = "failed"
        demo.check("fixer loop completed", False, f"{type(exc).__name__}: {exc}")
