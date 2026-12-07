# Decisions

Architecture decision log (decisions 1–33). Operational guides live in [README.md](../../README.md) and [Run Karto against your cluster](../site/run-on-your-cluster.md).

1. **Sessions**

   Decision: one graph per proxy process/run UUID; protocol session IDs are metadata. HTTP clients share that graph and are not rejected as second clients. Deploy one agent per process/port. Stdio normally means one chat/process/graph. Reset with `new_session` or `POST /api/session/new` per unrelated incident; follow-up questions reuse the investigation.
   Reason: modern MCP protocol IDs change per request and cannot provide graph identity or isolation.
   Implemented: `src/karto/proxy.py`, `serve.py`, `connections.py`; [Per-incident sessions](../site/connect-your-agent.md).

2. **GitHub merge link**

   Decision: `github-mcp-server` v2.1.0 has no `merge_commit_sha`. Join `Commit` to `PullRequest` on the PR number in the first message line (squash ending `(#N)`, or exact `Merge pull request #N from owner/branch` form), requiring `merged_at`. Rebase merges give no link; this is weaker evidence than a SHA.
   Reason: the PR's head SHA is not a merge commit and cannot prove merge lineage.
   Implemented: `mappings/github.yaml` and `src/karto/mapper.py`; [canonical merge rule](spec.md#github-merge-link).

3. **Kubernetes envelopes**

   Decision: configure `kubernetes-mcp-server` v0.1.3 with `list_output: yaml`. Map full list YAML text, ignoring compact structured rows; `pods_get` maps the structured full object.
   Reason: compact rows omit image and start time.
   Implemented: `mappings/kubernetes.yaml`, `fixtures/kubernetes`; [fixture sources](../../fixtures/README.md).

4. **Grafana discovery and time**

   Decision: `mcp-grafana` v2.3.0 `activeAt` means active since, equal to firing start only with `for: 0s`. Discover an unknown rule by list, then get detail; list summaries lack instance pod labels and `activeAt`.
   Reason: the graph must use source semantics, not fabricate a firing time or pod link.
   Implemented: `mappings/grafana.yaml`, `fixtures/grafana`, replay stubs.

5. **User-managed upstreams and credentials**

   Decision: users run and manage live MCP servers. `url:` connects over Streamable HTTP; an explicit stdio `command:` launches the user's transport subprocess, not a provisioned deployment. Replay stubs are the bundled exception. Recognised credential headers or page tokens require >= 8 characters; refuse literal YAML credentials, accept `${ENV_VAR}` templates or Connections page entry, scrub registered exact/escaped/URL/base64 forms, and decode `Basic`.
   Reason: configuration must not become a credential echo or an implicit deployment manager.
   Implemented: `config.py`, `connections.py`, and `redact.py` under `src/karto`; [Credential handling](../site/connections-and-credentials.md).

6. **Connections page**

   Decision: one tile per mapped server plus `Other MCP` (`toggle`/`URL`/`auth`/`Test`). Store settings in `sqlite3` (`0700` directory, `0600` DB), isolated per config path under `stores/<hash>` (or `stores/bundled` for the bundled demo) unless `--data-dir` or `KARTO_DATA_DIR` sets a flat directory. YAML seeds once with `seeded_config` and `seeded_yaml_sha256`, then DB wins; a different config on the same explicit directory fails on start, and same-config YAML drift warns on `stderr`, in MCP `instructions`, and on Connections. Tokens never return or log. **Apply & restart session** is all-or-nothing, drains calls, and writes `join_stats` before reset. `Host`/`Origin` protect writes; off-loopback viewer binds require the admin token.
   Reason: usable live wiring must not expose stored credentials or silently mix investigations.
   Implemented: `connections.py`, `viewer.py`, and `viewer_page.html`; [Connections page](../site/connections-and-credentials.md).

7. **Packaging and publication**

   Decision: runner routes are `uvx` from Git or Docker multi-arch (`amd64`/`arm64`) on `python:3.15.2-slim` (PyYAML 6.0.4 ships `cp315` libyaml wheels). The separate signed Relate CLI stays outside the proxy image.
   Reason: one-command replay must work across architectures while keeping libyaml performance and respecting third-party binary licensing.
   Implemented: `Dockerfile`, `.github/workflows/image.yml`, `compose.yaml`; [ways to try Karto](../../README.md#ways-to-try-karto).

8. **Viewer**

   Decision: viewer on `:8765` for `demo`/`serve`; graph read-only, **Answer only** enabled by default with a show-all toggle. **Hand off** provides copy controls and a live verified badge that drops to neutral on failed poll.
   Reason: the answer must remain legible, and a stale badge must not assert current verification.
   Implemented: `viewer.py`, `viewer_page.html`, and `demo.py`.

9. **Read-only evidence handoff**

   Decision: private copy -> `verify-evidence` -> serve that copy with Relate's separate signed binary read-only. `handoff-config` emits verified host-path MCP JSON; Docker export validates `RUN`. Integrity assumes a trusted ledger and is not an authorization boundary against same-OS-user tampering.
   Reason: post-check replacement of the source file must not alter what Relate opens.
   Implemented: `handoff.py` and `viewer.py`; [Hand off to a fixing agent](../site/handoff.md).

10. **Agent experience**

    Decision: deliver answers and Mermaid diagrams in chat; send operating instructions on `initialize`; ship Claude MCP configs and real-agent acceptance scripts.
    Reason: scripted demos verify plumbing, not agent behavior.
    Implemented: `graph_tools.py`, `proxy.py`, `examples/claude`, `scripts/agent-acceptance.sh`.

11. **Scoped-fix direction**

    Decision: investigate proxy stays read-only (`fix_scope` freezes one app-repository scope and restricts follow-up reads for a proposal); executable writes require separate human-signed tokens enforced by `agentgateway` + `scope-check` (decision 30).
    Reason: the investigating session must never mix broad read history with write authority.
    Implemented: `policy.py`, `fix_scope.py`, `repository` / `repositories` config; [Repository roles](../site/run-on-your-cluster.md).

12. **Shipped tools and planned storage**

    Decision: document only implemented tools and distinguish verified per-run path history from whole-graph storage. Ten local tools ship. `new_session` and `draft_mapping` exist only in `karto serve`. Merged per-session `evidence.rl` and whole-graph retention remain deferred.
    Reason: documented capabilities must match actual registered tools.
    Implemented: `graph_tools.py`, `graph_query.py`, `evidence.py`, `routes.py`, `connections.py`, `drafts.py`, `fix_scope.py`, `handoff_bundle.py`, `action_check.py`.

13. **Replay versus live demo**

    Decision: the quick-start demo runs deterministic replay (`synthetic` default and `homelab` captured 17-read fixture scenario) without cluster credentials or API keys.
    Reason: reproducible offline walkthroughs must remain separate from live cluster setups.
    Implemented: [fixtures/README.md](../../fixtures/README.md), [samples/README.md](../../samples/README.md), and `src/karto/demo.py`.

14. **Dependency policy**

    Decision: track current stable releases on `python:3.15.2-slim` with `uv.lock` pinned across Docker, local dev, and CI.
    Reason: reproducible builds and C `CSafeLoader` wheel support without undocumented version drift.
    Implemented: `pyproject.toml`, `uv.lock`, and `Dockerfile`.

15. **YAML parser**

    Decision: select one YAML parser per process (`CSafeLoader` / libyaml, else `SafeLoader` with a startup warning) and pin known syntax edge differences in `tests/test_yaml_loader.py`.
    Reason: parser selection must never silently change mapper behavior across environments.
    Implemented: `src/karto/mapper.py` and `tests/test_yaml_loader.py`.

16. **Milestone tracking**

    Decision: keep architectural docs focused on shipped behavior and open follow-ups rather than historical delivery schedules.
    Reason: avoids stale cut labels and confusing completed work with unbuilt plans.
    Implemented: [Concept & roadmap](concept-and-roadmap.md).

17. **Who keeps secrets from the agent**

    Decision: pass allowed read results to the agent unchanged (no global `redact_responses`), with one explicit exception class: log reads (`kubernetes` `pods_log` and Grafana `query_loki_logs`/`query_loki_patterns`), which return bounded lines scrubbed fail-closed through `redact_text` and write only metadata (`PodLog`/`LokiLog`) into the graph/ledger.
    Reason: least privilege at upstreams controls read scope, while unbounded container/Loki logs routinely echo secrets.
    Implemented: `proxy.py`, `redact.py`, `mapper.py`, `connections.py`; [Read-only policy and log redaction](../site/read-only-policy.md).

    | Layer | Responsibility |
    | --- | --- |
    | Least-privilege upstream credentials | GitHub token scopes, Kubernetes RBAC without `secrets` access, Grafana Viewer account |
    | MCP server config | `kubernetes-mcp-server` `read_only = true` and `denied_resources = ["Secret"]` |
    | Optional gateway / policy | Restricts upstream routes and injects tokens outside the proxy (`agentgateway`) |
    | Optional agent harness | Tool deny lists and output scanning |
    | Proxy | Returns reads unchanged (except bounded/redacted log reads), redacts graph/ledger copies, bans `Secret` mapping, never returns stored tokens to the UI |

18. **Proposal-stage read-only enforcement**

    Decision: `WriteGuard` denies all writes before dispatch; `fix_scope` narrows investigation reads to the verified answer path and learned PR files.
    Reason: separation between read-only investigation and external token-gated execution.
    Implemented: `policy.py`, `fix_scope.py`.

19. **Live topology separation**

    Decision: run the proxy locally or containerized without bundling cluster deployment manifests; live upstreams authenticate callers over HTTPS/gateway routes managed in the operator's infrastructure repository.
    Reason: keeps transport/caller isolation and infrastructure secrets separate from application code.
    Implemented: [Run Karto against your cluster](../site/run-on-your-cluster.md).

20. **Demo workload separation**

    Decision: keep live sample identities and recorded capture fixtures separate from default synthetic replay entities (`demo/shop`, PR `#42`).
    Reason: deterministic tests and walkthroughs should not depend on external repositories.
    Implemented: `fixtures/`, `samples/`, and `replay/`.

21. **Replay Secret reads**

    Decision: Kubernetes replay stubs model `denied_resources: Secret` and refuse Secret fixture reads.
    Reason: replay should match recommended least-privilege server config.
    Implemented: `src/karto/stubs/fixtures.py` and `tests/test_kubernetes_denied.py`.

22. **Real-agent acceptance**

    Decision: verify agent behavior with offline-tested checkers against real CLI transcripts (`agent-acceptance.sh`, `write-refusal-acceptance.sh`, `fix-it-acceptance.sh`), alongside deterministic pytest suites.
    Reason: scripted demos test plumbing; acceptance scripts test chat reasoning, Mermaid output, and refusal behavior.
    Implemented: `scripts/acceptance_check.py`, `scripts/write_refusal_check.py`, `scripts/fix_it_check.py`.

23. **GitOps evidence in the context graph**

    Decision: map Kargo and Argo CD kinds via `resources_get`/`resources_list` with `when:` kind/apiVersion filters (`Freight`, `Stage`, `Application`), joining `Freight -> ImageTag` (`PROMOTES_IMAGE`), `Stage -> Freight` (`HAS_FREIGHT`), `Application -> Pod` (`DEPLOYS`), and `Stage -> Application` (`AUTHORIZED_FOR`). `Application` and `Stage` stay evidence/candidates rather than proxy writes. Decision 29 adds `SYNCED_FROM` into `config` repositories.
    Reason: deployment state belongs beside incident paths without conflating read-only discovery with mutation.
    Implemented: `src/karto/mapper.py`, `mappings/kubernetes.yaml`, `viewer_page.html`, `fix_scope.py`.

24. **Keep answer paths only, plus what was checked**

    Decision: discard full working graphs on reset/exit; keep verified answer paths, hints encountered, refused calls, and checked record counts (`checked.json`).
    Reason: full session graphs accumulate stale and unrelated state; saved paths preserve verified lineage.
    Implemented: `ledger.py`, `policy.py`, `incidents.py`, `viewer.py`.

25. **Route hints store shape, never data**

    Decision: persist only abstract route shapes (start type, alert name, type sequence, tools, join rules, hints) for `past_routes` suggestions — never pod names, SHAs, or answers.
    Reason: past structures guide discovery without leaking stale or sensitive record values.
    Implemented: `src/karto/routes.py`, `graph_tools.py`.

26. **Model-drafted mappings only at setup time**

    Decision: let the agent propose YAML drafts (`draft_mapping`) from redacted samples, validate and preview diff/dry-run in Connections, and require explicit human **Approve** + **Apply**. Allow custom CamelCase `types:` and `edge:` declarations (context-only in `fix_scope`).
    Reason: lowers onboarding friction for new MCP servers while keeping runtime joins strictly rule-based.
    Implemented: `mapper.py`, `drafts.py`, `snapshot.py`, `viewer_page.html`.

27. **Generic fix handoff; writes stay outside the proxy**

    Decision: `handoff_bundle` exports a local, digest-verified `brief.md`, `path_NNNN.rl`, read-only Relate `mcp.json`, and `manifest.json` usable by any fixing agent; copy-only `handoff.targets` commands remain shell-escaped and unexecuted by the proxy.
    Reason: decouples investigation integrity from downstream agent execution.
    Implemented: `src/karto/handoff_bundle.py`, `viewer_page.html`.

28. **Measured evaluations across model families**

    Decision: run hash-frozen, isolated multi-arm evaluations (`direct` vs `proxy` vs `proxy-routes`) reporting both wins and misses across small and large worlds.
    Reason: ground claims about hallucinated links, accuracy, latency, and token overhead in repeatable measurements.
    Implemented: [Evaluation](../research/evaluation-log.md) and [Round 3 overview](../research/eval-round3-overview.md).

29. **Repository-qualified identities and config-change lineage**

    Decision: qualify `Commit` (`owner/repo@sha`) and `PullRequest` (`owner/repo#number`) keys from tool arguments; replace single `repository:` with `repositories:` entries carrying roles `app` (at most one, fix proposals allowed) and `config` (context-only GitOps evidence via `SYNCED_FROM`). Legacy `repository:` stays an alias for one `app` repo; ledger `schema_version` 2 preserves readability of older runs.
    Reason: separates application code changes from GitOps config repos safely without key collisions.
    Implemented: `mapper.py`, `config.py`, `policy.py`, `fix_scope.py`, `ledger.py`, `mappings/github.yaml`, `mappings/kubernetes.yaml`.

30. **Scoped execution stays outside the investigating proxy**

    Decision: derive action candidates (`action_targets.derive`) in `fix_scope`/`handoff_bundle`, then let `karto issue-token` and `karto scope-check` enforce human-approved JWT grants (`restart` on `/scoped/mcp`, one-PR GitHub fixes on `/scoped/github` via `contrib/fixer-issuer`) plus optional mTLS certificate binding (`cnf.x5t#S256`) and read-only `action_check`.
    Reason: investigation evidence bounds candidate scope, while explicit human approval and gateway enforcement gate mutations.
    Implemented: `action_targets.py`, `scope_issuer.py`, `scope_check.py`, `action_check.py`, `contrib/fixer-issuer/`; [Graph-scoped gateway access](graph-scoped-gateway-access.md).

31. **Rank equal-hop paths and preserve image registry identity**

    Decision: prefer running-image lineage over config lineage on equal-hop ties (returning other tied endpoints in `alternatives`); key `ImageTag` by canonical registry/repository + tag or digest preserving host ports, and attribute registry lookups per logical upstream.
    Reason: avoids hiding active image rollouts behind config chains and prevents cross-registry tag collisions.
    Implemented: `graph.py`, `graph_tools.py`, `mapper.py`, `config.py`, `tool_routing.py`, `store.py`, `mappings/oci-registry.yaml`.

32. **Preserve identifiers without weakening explicit secret scrubbing**

    Decision: exempt only exact proxy-minted IDs, bounded Prometheus metric names, and safe repository paths from entropy redaction while still running explicit secret/pattern scrubbing first.
    Reason: preserves correlatable trace/repo identifiers without letting credential-shaped strings leak.
    Implemented: `redact.py`.

33. **Tool refusal need not close an MCP session**

    Decision: support `x-scope-check-mode: metadata` on POST-only `/scoped/mcp` routes paired with plain fail-closed non-POST routes over a shared backend so `extAuthz` returns bounded JSON-RPC `-32001` denials cleanly without breaking Streamable-HTTP SSE sessions.
    Reason: allows a fixer agent to receive an explicit scope refusal and continue safe read calls within the same MCP session.
    Implemented: `scope_check.py` and `tests/test_scoped_gateway_e2e.py`.
