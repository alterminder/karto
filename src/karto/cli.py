from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

# Quiet FastMCP startup banners before any fastmcp import in this process; the
# settings are read at import time and the env is inherited by stub subprocesses.
os.environ.setdefault("FASTMCP_SHOW_SERVER_BANNER", "false")
os.environ.setdefault("FASTMCP_ENABLE_RICH_LOGGING", "false")

from . import __version__  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="karto",
        description="Read-only MCP context graph proxy: investigation, evidence and fix proposals.",
    )
    parser.add_argument("--version", action="version", version=f"karto {__version__}")
    subparsers = parser.add_subparsers(dest="command")

    demo = subparsers.add_parser(
        "demo",
        help="replay three scripted questions through the proxy and open the viewer",
        description=(
            "Replay three scripted questions through the real proxy. By default "
            "the upstreams are synthetic fixtures. --scenario homelab replays "
            "redacted captures from a real cluster instead. No cluster or model "
            "key is needed. The viewer listens on 127.0.0.1:8765. The ledger and "
            "handoff paths print after question 3, and the demo then waits for "
            "Ctrl+C. --exit skips that wait. --no-viewer runs headless."
        ),
    )
    demo.add_argument(
        "--scenario", choices=("synthetic", "homelab"), default="synthetic",
        help="replay synthetic fixtures (default) or redacted captures from a real cluster",
    )
    demo.add_argument(
        "--config",
        default=None,
        help=(
            "proxy config file (lookup: explicit --config, cwd proxy.yaml, "
            "source-checkout proxy.yaml, then bundled replay config)"
        ),
    )
    demo.add_argument(
        "--evidence-root", default=None, help="ledger root (default: from config)"
    )
    demo.add_argument(
        "--viewer-host",
        default="0.0.0.0" if os.environ.get("KARTO_IN_CONTAINER") == "1" else "127.0.0.1",
        help="session viewer bind host (default: 127.0.0.1, or 0.0.0.0 in Docker)",
    )
    demo.add_argument(
        "--viewer-port", type=int, default=None,
        help=("session viewer bind port (default: 8765; if busy, the next free port up to 8775, then any free port; an explicitly given busy port runs without the viewer)"),
    )
    demo.add_argument(
        "--no-viewer", action="store_true", help="do not serve the session viewer"
    )
    demo.add_argument(
        "--step-delay",
        type=float,
        default=1.5,
        help="seconds to pause between demo steps while the viewer is on",
    )
    demo.add_argument(
        "--exit",
        dest="exit_after",
        action="store_true",
        help="quit as soon as the demo finishes instead of serving until Ctrl+C",
    )
    demo.add_argument(
        "--fixer",
        action="store_true",
        help=(
            "after the investigation, run the local scoped fixer loop through "
            "agentgateway v1.7.0 + scope-check against a stub writer (no cluster "
            "is touched)"
        ),
    )

    export = subparsers.add_parser(
        "export-static",
        help="run the replay headless and write a self-contained static viewer site",
        description=(
            "Run the scripted replay headless and write a self-contained, "
            "read-only static site: the viewer page plus JSON snapshots of "
            "every step, answers, incidents list, path subgraphs and join "
            "statistics. Uses relative paths only, with no external network "
            "calls."
        ),
    )
    export.add_argument(
        "--out",
        required=True,
        help="output directory for the static replay site",
    )
    export.add_argument(
        "--scenario",
        choices=("synthetic", "homelab"),
        default="synthetic",
        help="replay synthetic fixtures (default) or redacted captures from a real cluster",
    )
    export.add_argument(
        "--config",
        default=None,
        help=(
            "proxy config file (lookup: explicit --config, cwd proxy.yaml, "
            "source-checkout proxy.yaml, then bundled replay config)"
        ),
    )
    export.add_argument(
        "--scenarios-dir",
        default=None,
        help=(
            "directory of recorded incident scenarios to include in the replay "
            "player (default: replay/scenarios if present, otherwise none; "
            "pass empty string to omit)"
        ),
    )

    check = subparsers.add_parser(
        "check-mappings",
        help="lint mapping YAML for missing producers, join keys and duplicate identities",
        description=(
            "Statically check mapping files or directories without starting the proxy. "
            "Explicit paths form one mapping set. By default, check the shipped "
            "mappings and the active config's mappings independently. "
            "Print one file:line diagnostic per error; exit 1 on errors, 0 when clean."
        ),
    )
    check.add_argument("paths", nargs="*", help="mapping YAML files or directories")
    check.add_argument("--config", default=None, help="active proxy config for the default mapping lookup")

    from .audit import QUERIES

    audit = subparsers.add_parser(
        "audit",
        help="run named read-only queries over past runs' ledger metadata",
        description=(
            "Aggregate recorded ledger metadata across all runs without writing "
            "files or contacting upstreams. Path exports are not opened or verified. "
            "Empty-result counts cover mapped tools; older runs say not recorded. "
            "Unreadable or oversized ledger files are skipped with notes."
        ),
    )
    audit.add_argument("--evidence-dir", default="evidence", help="ledger root (default: ./evidence)")
    audit.add_argument("--json", action="store_true", help="print JSON instead of a plain table")
    audit.add_argument("name", choices=("list", *QUERIES), help="query name, or list available queries")

    from .views import VIEWS

    views = subparsers.add_parser(
        "views",
        help="list named graph views (saved read-only Cypher) or run one over a recorded run",
        description=(
            "Named graph views ('lenses'): each is one read-only Cypher "
            "statement over the session graph, and the Cypher text is shown "
            "with the results. Without a name, list every view with its "
            "description and Cypher. With a name, run it over a recorded "
            "run's digest-verified path exports (the recorded graph), "
            "newest run first unless --run names one. No upstream is "
            "contacted and nothing is written."
        ),
    )
    views.add_argument("name", nargs="?", choices=tuple(VIEWS), default=None, help="view name, or omit to list all views")
    views.add_argument("--evidence-dir", default="evidence", help="ledger root (default: ./evidence)")
    views.add_argument("--run", "--session", dest="run", default=None, metavar="RUN_ID", help="recorded run ID (default: the newest run)")
    views.add_argument("--json", action="store_true", help="print JSON instead of plain text")

    verify = subparsers.add_parser(
        "verify-evidence",
        help="check each path file against the SHA-256 in its answer_path record",
        description=(
            "Verify path-file SHA-256 against a trusted answers.jsonl ledger. "
            "Missing files or mismatches exit nonzero. This is integrity "
            "relative to that ledger, not an authorization boundary: it "
            "neither serves Relate nor authorizes a fix."
        ),
    )
    verify.add_argument("answers", help="the session's answers.jsonl")
    verify.add_argument(
        "path_file",
        nargs="?",
        default=None,
        help="one path file to check (default: every path file the answers name)",
    )

    config = subparsers.add_parser(
        "handoff-config",
        help=(
            "print the fixer's gated MCP config with absolute paths, only if "
            "verify-evidence passes (run it on the host after a Docker export)"
        ),
        description=(
            "Verify evidence first, then print gated MCP JSON with absolute "
            "host paths. Missing files or mismatches exit nonzero with no "
            "config. Run on the host after Docker export; the reader's host "
            "needs the separate signed relate binary. The gate copies, "
            "verifies and serves that same private copy read-only. It assumes "
            "a trusted ledger and does not authorize writes."
        ),
    )
    config.add_argument("answers", help="the exported answers.jsonl")
    config.add_argument("path_file", help="the exported path file")

    issue = subparsers.add_parser(
        "issue-token",
        help="sign a short-lived graph-scope JWT from a verified handoff bundle",
        description=(
            "Verify a handoff bundle (manifest digests, O_NOFOLLOW reads), "
            "apply the approval policy and sign a short-lived ES256 JWT "
            "listing the approved scope. manual mode signs only when "
            "--approve equals the bundle's scope_id and --approve-action "
            "selects at least one grantable action (read the bundle first); "
            "auto mode signs only when every policy condition "
            "passes. The token goes to stdout only; an audit record (never "
            "the token) is written to the audit directory. Read-only towards "
            "every upstream. --keygen DIR instead creates an ES256 key pair "
            "(private key 0600) and a JWKS file for agentgateway and "
            "scope-check."
        ),
    )
    issue.add_argument("--keygen", metavar="DIR", default=None, help="create key.pem and jwks.json in DIR instead of issuing")
    issue.add_argument("--bundle", help="the handoff bundle directory")
    issue.add_argument("--policy", help="approval policy YAML (see examples/scoped-gateway/policy.yaml)")
    issue.add_argument("--key", help="private key PEM (from --keygen)")
    issue.add_argument("--issuer", help="the iss claim")
    issue.add_argument("--audience", help="the aud claim")
    issue.add_argument("--subject", help="the sub claim: who asked (free text)")
    issue.add_argument("--approve", default=None, help="manual mode: the bundle's scope_id, typed after reading the bundle")
    issue.add_argument(
        "--approve-action", action="append", default=None, metavar="KIND:RESOURCE:ACTION",
        help="manual mode: approve this exact action; RESOURCE is namespace/name or name; repeatable",
    )
    issue.add_argument(
        "--audit-dir", default=None,
        help="audit record directory (default: issued/ next to the bundle, never inside it)",
    )
    issue.add_argument(
        "--agent-id", default=None, metavar="SPIFFE_ID",
        help="bind the token to this agent identity (spiffe://...); signs the RFC 8705 "
             "cnf.x5t#S256 thumbprint of --agent-cert, so the token is useless without "
             "the agent's mTLS key. Omit both for an unbound bearer token",
    )
    issue.add_argument(
        "--agent-cert", default=None, metavar="PEM",
        help="the agent's client certificate (exactly one PEM block); its first SPIFFE URI SAN must equal --agent-id; requires --agent-id",
    )

    scope_check = subparsers.add_parser(
        "scope-check",
        help="run the agentgateway extAuthz sidecar that enforces the token's scope",
        description=(
            "The agentgateway extAuthz HTTP service, run as a sidecar on "
            "localhost. Re-verifies the token forwarded in x-scope-token "
            "(leeway 0, all scope claims required) and allows a tools/call "
            "only when its arguments name a resource in the token's scope, "
            "per the rules file. A write rule (action + target_kind) also "
            "requires the approved action and pod in the token, and each "
            "allowed write consumes the token's jti (single use; reads stay "
            "allowed until exp). The protocol verbs pass with a valid token "
            "and no body: GET (SSE stream) and DELETE (session end); any "
            "other HTTP method is refused. Fails closed: no batches, no "
            "missing or truncated body on POST, unknown methods and tools "
            "refused. One log line per decision (tool calls and denies at "
            "INFO, other allows at DEBUG); the token is never logged. It "
            "calls no upstream; the only files it writes are the optional "
            "--state-file and --github-state-file. A github: rule "
            "enforces the signed scope over the brokering route's four "
            "GitHub tools: approved repository only, branch "
            "fix/<scope_id> only rooted at the signed base_branch (never "
            "the live default unless verified equal), push paths exactly "
            "equal to an approved_paths file, a cumulative 20-file push "
            "cap and one PR per scope in durable state guarded by a "
            "process-shared file lock. Branch ancestry and the actual PR "
            "diff are verified through the read-only GitHub API "
            "(--github-api-base; token in --github-token-env, public repos "
            "read anonymously); if that boundary cannot be reached, the "
            "write is refused (fail closed). PRs are not single-use on the "
            "jti. A token signed with issue-token --agent-id/--agent-cert "
            "is certificate-bound: the gateway must forward the "
            "verified downstream identity in x-agent-spiffe-id and "
            "x-agent-client-cert (base64 PEM, from source.tls, client "
            "copies overwritten); a missing or mismatched identity denies "
            "every request. Unbound tokens behave as before, unless the "
            "route sends x-scope-check-require-binding: true (gateway-set "
            "via extAuthz addRequestHeaders) or --require-binding is set: "
            "then a token without a valid cnf claim is denied too. The "
            "header can only make checks stricter."
        ),
    )
    scope_check.add_argument("--jwks", required=True, help="JWKS file (from issue-token --keygen)")
    scope_check.add_argument("--issuer", required=True, help="the required iss claim")
    scope_check.add_argument("--audience", required=True, help="the required aud claim")
    scope_check.add_argument("--rules", required=True, help="tool rules YAML (see examples/scoped-gateway/scope-rules.yaml)")
    scope_check.add_argument("--host", default="127.0.0.1", help="bind host (default: 127.0.0.1)")
    scope_check.add_argument("--port", type=int, default=8080, help="bind port (default: 8080)")
    scope_check.add_argument(
        "--state-file", default=None,
        help="append-only 0600 file of consumed write jtis, so single use holds across restarts and across sidecars that share the file",
    )
    scope_check.add_argument(
        "--github-state-file", default=None,
        help="0600 JSON file (under a 0700 directory) of per-scope GitHub write state: "
             "bound generation, cumulative pushed files, one-PR flag (rules with github:)",
    )
    scope_check.add_argument(
        "--github-api-base", default="https://api.github.com",
        help="GitHub REST base for the read-only diff/ancestry checks of github: rules",
    )
    scope_check.add_argument(
        "--github-token-env", default="KARTO_GITHUB_READ_TOKEN",
        help="environment variable holding the read-only GitHub token (optional; "
             "public repositories read anonymously)",
    )
    scope_check.add_argument(
        "--require-binding", action="store_true",
        help="always require a certificate-bound token (cnf claim); otherwise "
             "only routes that send x-scope-check-require-binding: true require it",
    )
    scope_check.add_argument(
        "--log-level", default="INFO", type=str.upper,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="decision log level (default: INFO; DEBUG also logs non-tool-call allows)",
    )

    cfg = subparsers.add_parser(
        "config",
        help="manage Connections store configuration and stored secrets",
        description="Manage the Connections settings store (karto.db).",
    )
    cfg.set_defaults(config_help=cfg.print_help)
    cfg_sub = cfg.add_subparsers(dest="config_command")
    enc = cfg_sub.add_parser(
        "encrypt-secrets",
        help="re-encrypt every stored secret in karto.db with KARTO_DB_KEY or KARTO_DB_KEY_FILE",
        description=(
            "One-shot migration: decrypt every stored secret in karto.db "
            "(legacy plaintext rows and already-encrypted rows), encrypt them "
            "with AES-256-GCM using KARTO_DB_KEY or KARTO_DB_KEY_FILE, rewrite "
            "them inside one write transaction, and VACUUM the database. The "
            "write lock covers the whole migration, so a token saved by a "
            "running proxy during it is kept, not restored to an older one. "
            "Fails closed without modifying the database when the key is "
            "missing or wrong."
        ),
    )
    enc.add_argument(
        "--config",
        default=None,
        help=(
            "proxy config file whose per-config store to encrypt (lookup matches "
            "serve; ignored when --data-dir or KARTO_DATA_DIR is set)"
        ),
    )
    enc.add_argument(
        "--data-dir",
        default=None,
        help=(
            "Connections store directory holding karto.db (default: "
            "$KARTO_DATA_DIR, else a per-config directory under "
            "$XDG_DATA_HOME/karto/data/stores/ or ~/.local/share/karto/data/stores/)"
        ),
    )

    serve = subparsers.add_parser(
        "serve",
        help="serve the read-only proxy, one agent per process and port",
        description=(
            "One proxy process serves one agent session. Over HTTP the proxy "
            "does not refuse a second client: modern MCP clients send no "
            "stable session ID, so there is nothing reliable to refuse "
            "against. Every client that connects shares the same "
            "process-level graph, mapper and ledger, so a second client reads "
            "and extends the first client's evidence. One agent per process "
            "is a deployment rule, not an enforced lock: separate agents "
            "require separate proxy processes and ports. Independent MCP "
            "sessions are not isolation. Stdio normally means one chat, "
            "process and graph. new_session or POST /api/session/new resets "
            "per unrelated incident; follow-up questions reuse the graph. "
            "All upstream writes are refused: mapped-server read hints or "
            "reviewed read_tools allow reads, write_tools overrides come "
            "first, and Other MCP fails closed. fix_scope is shipped: with "
            "one configured repository it restricts reads for a chat proposal "
            "that says nothing was written, never permits writes. "
            "proxy.yaml seeds Connections only once; then owner-only SQLite "
            "wins for upstreams. Viewer writes check Host and Origin and "
            "require an admin token when --viewer-host is off loopback."
        ),
    )
    serve.add_argument(
        "--config",
        default=None,
        help=(
            "proxy config file (lookup: explicit --config, cwd proxy.yaml, "
            "source-checkout proxy.yaml, then bundled replay config)"
        ),
    )
    mode = serve.add_mutually_exclusive_group()
    mode.add_argument(
        "--stdio", action="store_true", help="serve over stdio (the default)"
    )
    mode.add_argument(
        "--http",
        action="store_true",
        help=(
            "serve over streamable HTTP (one trusted agent; all clients share "
            "the session graph and ledger)"
        ),
    )
    serve.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000, help="HTTP bind port (default: 8000)")
    serve.add_argument(
        "--viewer-host", default="127.0.0.1",
        help="session viewer bind host (default: 127.0.0.1; use 0.0.0.0 in Docker)",
    )
    serve.add_argument(
        "--viewer-port", type=int, default=None,
        help=("session viewer bind port (default: 8765; if busy, the next free port up to 8775, then any free port; an explicitly given busy port runs without the viewer)"),
    )
    serve.add_argument(
        "--no-viewer", action="store_true", help="do not serve the session viewer"
    )
    serve.add_argument(
        "--data-dir",
        default=None,
        help=(
            "Connections store directory holding karto.db (default: "
            "$KARTO_DATA_DIR, else a per-config directory under "
            "$XDG_DATA_HOME/karto/data/stores/ or "
            "~/.local/share/karto/data/stores/; directory 0700, file 0600)"
        ),
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    from .redact import install_log_scrubber

    install_log_scrubber()

    if args.command == "demo":
        from .demo import run_demo

        return run_demo(
            args.config,
            evidence_root=args.evidence_root,
            scenario=args.scenario,
            viewer_host=args.viewer_host,
            viewer_port=args.viewer_port,
            no_viewer=args.no_viewer,
            step_delay=0.0 if args.no_viewer else args.step_delay,
            exit_after=args.exit_after,
            fixer=args.fixer,
        )

    if args.command == "export-static":
        from .demo import export_static
        from .replay_frames import DigestDriftError

        try:
            return export_static(
                args.out,
                args.config,
                scenario=args.scenario,
                scenarios_dir=args.scenarios_dir,
            )
        except (DigestDriftError, FileNotFoundError, ValueError) as error:
            print(f"export-static failed: {error}", file=sys.stderr)
            return 1

    if args.command == "check-mappings":
        from .check_mappings import check_mappings

        return check_mappings(args.paths, config=args.config)

    if args.command == "audit":
        from .audit import print_audit

        try:
            return print_audit(args.evidence_dir, args.name, as_json=args.json)
        except OSError:
            print("audit: evidence directory is unreadable", file=sys.stderr)
            return 2

    if args.command == "views":
        from .views import print_views

        try:
            return print_views(
                args.evidence_dir, args.name, run_id=args.run, as_json=args.json
            )
        except FileNotFoundError as error:
            print(f"views: {error}", file=sys.stderr)
            return 2
        except (OSError, ValueError) as error:
            print(f"views: {error}", file=sys.stderr)
            return 1

    if args.command == "verify-evidence":
        from .handoff import verify_evidence

        return verify_evidence(args.answers, args.path_file)

    if args.command == "handoff-config":
        from .handoff import handoff_config

        return handoff_config(args.answers, args.path_file)

    if args.command == "issue-token":
        import jwt

        from . import scope_issuer

        if args.keygen:
            try:
                key_path, jwks_path = scope_issuer.keygen(args.keygen)
            except OSError as error:
                print(f"keygen refused: {error}", file=sys.stderr)
                return 2
            print(f"private key: {key_path}\nJWKS: {jwks_path}", file=sys.stderr)
            return 0
        missing = [
            name for name in ("bundle", "policy", "key", "issuer", "audience", "subject")
            if not getattr(args, name)
        ]
        if missing:
            print("issue-token needs --" + " --".join(missing), file=sys.stderr)
            return 2
        try:
            policy = scope_issuer.load_policy(args.policy)
            token, record, claims = scope_issuer.issue(
                args.bundle, policy,
                key_pem=Path(args.key).read_bytes(),
                issuer=args.issuer, audience=args.audience, subject=args.subject,
                approve=args.approve, approve_actions=args.approve_action, audit_dir=args.audit_dir,
                agent_id=args.agent_id,
                agent_cert=Path(args.agent_cert).read_bytes() if args.agent_cert else None,
            )
        except (OSError, ValueError, TypeError, jwt.PyJWTError) as error:
            print(f"issue-token refused: {error}", file=sys.stderr)
            return 2
        print(scope_issuer.summary(claims), file=sys.stderr)
        if token is None:
            print("refused; nothing was signed:", file=sys.stderr)
            for reason in record["reasons"]:
                print(f"  - {reason}", file=sys.stderr)
            return 1
        print(token)
        return 0

    if args.command == "scope-check":
        from .scope_check import run_scope_check

        try:
            return run_scope_check(
                args.jwks, args.issuer, args.audience, args.rules,
                host=args.host, port=args.port, state_file=args.state_file,
                github_state_file=args.github_state_file,
                github_api_base=args.github_api_base,
                github_read_token=os.environ.get(args.github_token_env),
                log_level=args.log_level, require_binding=args.require_binding,
            )
        except (OSError, ValueError) as error:
            print(f"scope-check refused to start: {error}", file=sys.stderr)
            return 2

    if args.command == "config":
        if args.config_command == "encrypt-secrets":
            from .resources import resolve_replay_config, store_data_dir, user_data_dir
            from .store import DB_NAME, StoreKeyError, load_db_key, open_store

            if args.data_dir is not None:
                data_dir = Path(args.data_dir)
            elif os.environ.get("KARTO_DATA_DIR"):
                data_dir = user_data_dir()
            else:
                config_path, bundled = resolve_replay_config(args.config)
                data_dir, _ = store_data_dir(config_path, bundled=bundled)
            db_path = data_dir / DB_NAME
            if not db_path.is_file():
                hint = ""
                legacy_db = user_data_dir() / DB_NAME
                if legacy_db != db_path and legacy_db.is_file():
                    hint = (
                        f" (a previous shared store exists at {legacy_db}; "
                        f"pass --data-dir {legacy_db.parent} to encrypt it)"
                    )
                print(
                    f"config encrypt-secrets: no {DB_NAME} found in {data_dir}{hint}",
                    file=sys.stderr,
                )
                return 2
            try:
                key = load_db_key()
                if key is None:
                    print(
                        "config encrypt-secrets: requires KARTO_DB_KEY or KARTO_DB_KEY_FILE",
                        file=sys.stderr,
                    )
                    return 2
                store = open_store(data_dir, key=key)
                try:
                    stats = store.encrypt_secrets()
                finally:
                    store.close()
            except (StoreKeyError, OSError) as error:
                print(f"config encrypt-secrets failed: {error}", file=sys.stderr)
                return 2
            print(
                f"encrypted {stats['total']} secret(s) in {db_path} "
                f"({stats['migrated_plaintext']} from plaintext, "
                f"{stats['reencrypted']} re-encrypted)"
            )
            return 0
        args.config_help()
        return 0

    if args.command == "serve":
        from .serve import run_serve
        from .store import StoreConfigError, StoreKeyError

        transport = "http" if args.http else "stdio"
        try:
            return run_serve(
                args.config,
                transport=transport,
                host=args.host,
                port=args.port,
                viewer_host=args.viewer_host,
                viewer_port=args.viewer_port,
                no_viewer=args.no_viewer,
                data_dir=args.data_dir,
            )
        except (StoreKeyError, StoreConfigError) as error:
            print(f"serve refused to start: {error}", file=sys.stderr)
            return 2

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())