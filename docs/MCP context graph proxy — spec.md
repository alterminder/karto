# Karto — system specification

Technical architecture specification for **Karto** (MCP context graph proxy). For installation and run modes see [README.md](../README.md); for operator configuration see [Live setup](live-setup.md).

## Brief

Point Karto at your MCP servers, and a graph of what the agent has seen builds itself while the agent works.

A Python MCP proxy sits between an agent and user-managed MCP servers. Allowed read results return unchanged (one exception class: log reads `pods_log` and Grafana `query_loki_logs`/`query_loki_patterns` are line-bounded and redacted before reaching the agent, on every returned channel); upstream writes are refused before dispatch. A redacted copy of mapped results builds an in-memory Relate graph. Reviewed YAML joins connect records across servers, and every hop records its source calls. `graph_path` returns a path, time order, receipts and Mermaid for an answer in chat. `new_session` resets per incident; `fix_scope` restricts reads for a proposal that says nothing was written. Answer paths persist in a per-run ledger. `graph_neighbours`, guarded read-only `graph_query`, cross-session `evidence_query`, `past_routes`, `draft_mapping` and `handoff_bundle` are also built.

The [numbered decision log](decisions.md) records key architectural decisions (1–33). [Live setup](live-setup.md) and [README.md](../README.md) cover read-only policy, credential handling, Connections UI, incident lifecycle, handoff, and packaging.

## Scope: implemented capabilities and backlog

All core Phase 1–5 proxy and scoped-gateway capabilities below are built. These tables describe proxy capabilities, not pre-provisioned upstream clusters.

| Must-have | Status |
| --- | --- |
| Read-only MCP proxy; redaction before graph/ledger capture | Built |
| Reviewed YAML mapper, extensible record types, exact joins and ToolCall provenance | Built |
| `graph_path`, partial chains, hints, source-time order and Mermaid | Built |
| Per-run JSONL evidence, verified path exports and join statistics | Built |
| Synthetic and captured homelab replays; judge route and sample path | Built |
| Read-only session viewer with answer focus | Built |

| Add-back | Status |
| --- | --- |
| Connections reviewed reads, per-incident resets and human-approved mapping drafts | Built |
| Declared node types and custom join edge types | Built |
| Read-only Relate handoff, host config, local `handoff_bundle` and copy-only targets | Built |
| Multi-arch Docker build and in-chat/real-agent acceptance harnesses | Built; public release and live video remain |
| Repository-role policy and scoped proposals | Built; upstream writes remain denied |
| Static replay for both scenarios | Built export and artifact workflow; public hosting remains |
| Incident history, checked counts and cross-run `evidence_query` | Built over verified per-run paths |
| Route shapes, `past_routes` and route suggestions | Built; evaluation arm exists, savings not yet measured |
| Frozen evaluation | Two completed rounds; current-build rerun remains |
| Suggested joins | Setup-time agent drafts with human approval built; automatic statistical discovery/approval not built |
| `graph_neighbours` / guarded `graph_query` | Built |
| Argo CD/Kargo, Events, Hubble/policies/DNS, registry, pod metrics, certificates/storage, config lineage | Built mappings; live coverage varies by upstream and RBAC |
| Per-session `evidence.rl` and whole-graph snapshot retention | Deferred |
| Gateway-scoped JWT issuer/checker (`issue-token`, `scope-check`) | Built outside the investigating proxy |
| GitHub App fixer tokens (`contrib/fixer-issuer`) | Built for `/scoped/github` with durable PR limits and file-mode guards |
| Executable draft restore and other in-proxy fixes | Out of scope; no in-proxy upstream write authority |

For live deployment setup and scope-check metadata refusal wiring, see [Live setup](live-setup.md) and [Graph-scoped gateway access](graph-scoped-gateway-access.md).

## Problem, and why not `relate serve --mcp`

Agents pull separate JSON blobs from several MCP servers. A cross-server question makes the agent hold and join them in context, spending tokens and risking invented links.

Relate already has an MCP server (`get_schema`, `read_cypher`, `write_cypher`). Having the agent populate it would not provide the proxy's four properties:

- **Automatic:** the agent spends no tokens writing the graph.
- **Deterministic:** reviewed YAML defines the joins, not a model's guess.
- **Provenance:** nodes and edges point to every call that produced them.
- **Cross-server:** exact keys connect records from different systems.

## Architecture

![Architecture: allowed reads dispatch through a write gate and return unchanged (log reads excepted: line-bounded and redacted); a redacted copy is mapped into one in-memory graph per process. graph_path returns receipts and Mermaid to chat. fix_scope restricts proposal reads; new_session and Connections Apply reset the graph. The viewer reads the graph and a per-run ledger retains paths.](architecture.svg)

The guard precedes upstream dispatch. Allowed results go back as-is — except the log reads (`pods_log`, `query_loki_logs`, `query_loki_patterns`), which are line-bounded and redacted before the agent sees them (see [Read-only policy](../README.md#read-only-policy)); capture errors do not turn an allowed read into a failure. The copy passes through redaction and mapping into Relate. `graph_path` reads that graph and records its result in the ledger; the agent writes the final answer in chat, which the proxy cannot see.

FastMCP provides aggregation and transport. This project adds graph capture and a read-only policy, not a replacement gateway.

## Where it sits

![Direct MCP upstreams or a gateway behind the proxy; user-managed servers, one agent per proxy process and port.](placement.svg)

The proxy sits directly behind the agent. Upstreams may be individual servers, gateways, or gateways plus unrouted direct servers. Users manage live servers; the proxy does not bundle or provision them. A configured `command` explicitly launches a user's stdio transport subprocess; a `url` connects to Streamable HTTP. Bundled fixture stubs are the replay exception.

A `kind: gateway` HTTP upstream carries explicit prefix or exact-name routes to existing mapped servers. Prefix routes strip the configured prefix for mapping and policy; exact names remain unchanged. Agent-facing names retain `<gateway>_<original tool>` even for one upstream. Overlapping routes, upstream names overlapping at an underscore boundary, and conflicting logical-server ownership are rejected; policy and provenance use listing-time upstream/tool registrations rather than re-splitting exposed names. Unrouted tools and gateway resources/prompts fail closed. A mapping's read/write overrides, hint trust, inventory drift, Secret ban and repository pin still apply to each logical server. Missing hints permit only reviewed `read_tools`.

agentgateway 1.7.0 is the recommended gateway for identity, per-tool authorization, guardrails, downstream credentials and telemetry; karto independently enforces its read-only boundary and adds the graph. The authenticated local replay example verifies `<target>_<tool>` naming with `prefixMode: always`, preserved annotations, three demo paths and graph parity with direct servers. See [versioned references and runner](../README.md#recommended-behind-agentgateway). An unmapped Other MCP gateway remains fail-closed, not an automatic passthrough.

One process/run UUID owns one graph. Protocol session IDs are metadata, even when they change per request. HTTP does not refuse a second client: every client shares the process graph. Deploy one agent per process and port. Stdio normally means one chat, process and graph. A long-lived HTTP process uses `new_session` or `POST /api/session/new` at a new unrelated incident, never per question (see the [incident lifecycle](../README.md#per-incident-sessions)).

## Setup

1. Configure user-run upstream URLs and credential templates before the first `serve`, or use Connections. YAML seeds `karto.db` once; after that the DB wins for upstreams, routes and connection mode. Other settings still come from YAML.
2. Supply reviewed mapping files. Five server mappings ship: GitHub, Kubernetes, Grafana, Hubble and OCI registry. Adding a server is configuration; mapping its data still needs review.
3. Connect the agent. The proxy sends operating instructions at initialize: fetch narrowly, follow hints, report links and source times, include the returned Mermaid, and make fixes as proposals. No special user prompt is required. [Claude configs and acceptance](../README.md#use-it-from-claude) are supplied.

| Server | Built mappings | Notes |
| --- | --- | --- |
| GitHub MCP | Repository-qualified Commit/PR; app/config roles | Supports `app` and read-only `config` repo pins |
| Kubernetes MCP | Pod/ImageTag, container status, Events, Argo CD/Kargo, metrics, Certificate, Longhorn Volume/PVC, Policy, `pods_log` metadata (never log text) | Requires `list_output: yaml` and `denied_resources: ["Secret"]` |
| Grafana MCP | Alerts, bounded Prometheus pod metrics, `query_loki_logs` metadata (never log text) | Supports Alertmanager/Prometheus/Loki tools |
| User-run Hubble MCP | Flow summaries, denial-policy links and DNS observations | Connects to a user-run read-only Hubble MCP server |
| User-run OCI registry MCP | ImageTag -> ImageDigest -> revision Commit | Resolves tags to digests and OCI revision commits |
| Argo Rollouts, Kyverno | None | Not in current release |

The Kubernetes server needs `list_output: yaml`: compact structured list rows have no image or start time and are ignored. `pods_get` uses the structured full object. Recommended server config is `read_only = true` with `Secret` in `denied_resources` and least-privilege RBAC. The replay stubs model Secret-read refusals (`fixtures/README.md`). GitOps kinds share `resources_get`/`resources_list` through the same Kubernetes MCP server rather than separate Argo CD or Kargo MCP servers.

One Grafana upstream covers Prometheus, Loki and alerts. Alerts and selected pod metrics are mapped; `query_loki_logs` maps metadata only (`LokiLog`, the query hashed, joined to `Pod` via `LOGS_OF`), and free-text log lines are never mapped. Loki log reads are bounded and redacted like `pods_log`; under `fix_scope` the LogQL selector must bind the on-path Pod's namespace and pod with plain equality matchers. Pod names repeat across namespaces, so joins use namespace plus name.

### How it runs

| Mode | Command | Result |
| --- | --- | --- |
| Local demo (uv) | `uvx --from git+https://github.com/alterminder/karto karto demo` | Replay and viewer on localhost:8765 |
| Docker demo | `docker run --rm -p 8765:8765 ghcr.io/alterminder/karto demo --viewer-host 0.0.0.0` | Same replay bound to container interface |
| Local stdio proxy | `karto serve --stdio` | MCP over stdio, optional viewer |
| Local HTTP proxy | `karto serve --http --host 127.0.0.1 --port 8000` | Shared process graph; one agent per port |

Passing `demo` replaces the image `CMD`, so Docker invocations pass `--viewer-host 0.0.0.0` (the default `CMD` sets it automatically). Multi-arch images (`amd64`/`arm64`) use `python:3.15.2-slim` with `uv.lock`; the signed Relate CLI stays outside the proxy image.

### Live setup and workload isolation

Operator setup (local Kubernetes `k8s` profile, `agentgateway` routes, Connections UI, and RBAC) lives in [Live setup](live-setup.md). Live clusters remain external to the repository; synthetic fixture identities (`demo/shop`, PR `#42`) stay separate from recorded capture scenarios.

## Graph model and provenance

Five domain types form the demo path: `Alert`, `Pod`, `ImageTag`, `Commit` and `PullRequest`. Three GitOps evidence types extend the incident with deploy state: `Freight`, `Stage` and `Application`. Kargo Promotion attempt records are not represented: the Stage's current freight summary (`status.freightSummary`) is the only freight evidence. Their `fix_scope` read role is context-only. A separate `action_targets` list can nominate Application `sync` and Stage `promote`; those candidates authorize nothing, and neither write is implemented. `Application.sync_revision` follows into the config repository its `spec.source.repoURL` names (the `SYNCED_FROM` join, matched only for repositories configured with the `config` role; decision 29). `ToolCall` holds provenance.

| ToolCall property | Meaning |
| --- | --- |
| `src_server`, `src_tool` | Logical mapped server and unprefixed tool |
| `src_gateway` | Gateway transport name, present only for routed calls |
| `call_id`, `called_at` | Proxy-assigned call ID and observation time |
| `mapping_rev` | Mapping revision |

Each call that returns a record adds `(:ToolCall)-[:OBSERVED]->(record)`. Repeated upserts retain all calls. Edges carry `call_ids`; every non-`OBSERVED` edge also carries `basis` (`record` or `join`), de-duplicated `rules` and categorical `match` (`same-record`, `exact` or `normalised:<steps>`), and joins also carry `join_key` and the matched normalised value. `graph_path` excludes `OBSERVED`: otherwise two unrelated pods from one list would form a false path through their call. `graph_neighbours` preserves the same rule.

```mermaid
flowchart TB
    Alert["Alert: checkout 5xx<br/>Grafana"]
    Pod["Pod checkout-7f9c<br/>Kubernetes"]
    Tag["Image tag a1b2c3d<br/>Kubernetes"]
    Commit["Commit a1b2c3d<br/>GitHub"]
    PR["Pull request #42<br/>GitHub"]
    Alert -. "FIRED_ON · namespace + pod" .-> Pod
    Pod -- "RUNS_IMAGE · one tool result" --> Tag
    Tag -. "BUILT_FROM · tag = SHA" .-> Commit
    Commit -. "MERGED_VIA · message PR number" .-> PR
```

Solid edges come from one result. Dashed edges are joins: two cross servers and the third stays within GitHub. Source timestamps are copied as observations, never inferred from call time.

The GitOps links are all joins, over the Kargo freight's image tag and namespace/name keys:

```mermaid
flowchart LR
    Pod["Pod<br/>mcgp-demo namespace"]
    Tag["Image tag 40-hex"]
    Freight["Freight"]
    Stage["Stage checkout"]
    App["Application mcgp-demo"]
    Freight -. "PROMOTES_IMAGE · image tag" .-> Tag
    Stage -. "HAS_FREIGHT · namespace + freight" .-> Freight
    Stage -. "AUTHORIZED_FOR · namespace:stage" .-> App
    App -. "DEPLOYS · destination namespace" .-> Pod
    Pod -- "RUNS_IMAGE" --> Tag
```

The `HAS_FREIGHT` join links only the current deployed freight named by the Stage's `status.freightSummary` (derived from the current `freightHistory` entry); `status.lastPromotion` is only the last completed attempt (it can be Failed or older than what is deployed) and is deliberately not used. Multi-origin summaries (`n/m Fulfilled`) yield no scalar Freight join. Promotion attempt records (Failed, Running or older Succeeded) map nothing and never change Stage evidence; a history fan-out would need per-attempt semantics and stays out of scope.

## Mapping config and join rules

The shipped Kubernetes list mapping is:

```yaml
server: kubernetes
tools:
  pods_list:
    source: text
    each: "$[*]"
    node: Pod
    key: [metadata.namespace, metadata.name]
    props:
      name: metadata.name
      namespace: metadata.namespace
      uid: metadata.uid
    time: status.startTime
    time_meaning: started_at
    edges:
      - type: RUNS_IMAGE
        to: ImageTag
        key: "spec.containers[0].image | image_ref"
        props:
          repository: "spec.containers[0].image | image_repository"
          tag: "spec.containers[0].image | tag"
joins:
  - from: ImageTag.tag
    to: Commit.sha
    normalise: [strip_v_prefix, lowercase]
```

- An allowed tool with no node mapping adds no domain records; a server without a mapping file is governed by the Other MCP refusal policy.
- A tool mapping may carry an optional `when` filter (exact string match on record fields such as `kind` and `apiVersion`) and a tool may list several variants; the first variant whose `when` matches a record maps it, a record no variant matches is not mapped, and variants of one tool must share `source` and `each`. An invalid `when` fails at load with `MappingError`; mappings without `when` are unchanged.
- A path key the field token cannot name is written `metadata.annotations["kargo.akuity.io/authorized-stage"]`; `colon_to_slash` normalises a `namespace:stage` annotation to the Stage's `namespace/name` join value.
- Runtime joins use reviewed YAML only. `draft_mapping` supplies a setup-time brief, validates an agent's draft and requires human approval plus Apply. Automatic statistical join discovery and `human`/`auto` runtime modes are not built.
- ImageTag keys use a canonical registry/repository plus tag or digest, preserving registry `host:port`. Single-component Docker Hub names become `docker.io/library/<name>`. Registry-result attribution comes from `registry:` on the direct upstream or gateway route, never the MCP endpoint URL or another result. `get_image_info` joins a Pod's image without first listing tags.
- Joins compare normalised keys exactly, never fuzzily. A redaction-altered value cannot be a key or join component.
- YAML uses one parser per process: CSafeLoader/libyaml, or SafeLoader with a warning. Real-server block YAML is equivalent; known edge differences are tested (see [parser policy](../README.md#development)).
- Grafana `activeAt` means active since, not firing start unless `for: 0s`. An unknown rule UID needs `operation=list` then `operation=get`; summaries have no instance pod labels or activeAt, so only detail maps an Alert.

### GitHub merge link

This is the canonical merge-link rule. github-mcp-server v2.1.0 returns no `merge_commit_sha`. `Commit -[:MERGED_VIA]-> PullRequest` joins `Commit.pr_number` to `PullRequest.number`. Exactly two first-line conventions count:

- Squash: `... (#N)` at the end of the first line.
- Merge commit: `Merge pull request #N from <owner>/<branch>` as the whole first line, with non-empty owner and one whitespace-free branch token (slashes allowed); trailing prose invalidates it.

The PR must have non-empty `merged_at`; `merged` alone is insufficient. Open or closed-but-unmerged PRs get no link. Rebase merges give no link. Message/number evidence is weaker than a SHA, and the recorded join key identifies the convention. The join matches within one repository: Commit keys are `owner/repo@sha` and PullRequest keys `owner/repo#number` (decision 29), and the matched value carries the repository.

**Argo CD (shipped):** `Application.sync_revision` equals a Commit's full SHA in the config repository named by `spec.source.repoURL` (`SYNCED_FROM`, matched only for configured config-role repositories), including GitOps changes with no image. **Kargo (shipped, bounded):** the Freight's first image tag joins Freight to ImageTag (and so to Commit through the image-tag join, app-role commits only). Freight commit IDs, Promotion history and multi-image Warehouses stay out of scope.

## Tools exposed to the agent

Upstream names, schemas and annotations are listed under server prefixes; listing a write does not permit executing it. [Tools](../README.md#tools-added-for-the-agent) lists inputs and outputs. Current status:

| Tool | Status | Role |
| --- | --- | --- |
| `graph_path` | Built | Shortest or partial path, receipts, source-time order, Mermaid and hints |
| `new_session` | Built in serve | Reset the incident graph while preserving prior evidence |
| `fix_scope` | Built | Freeze or re-check exact proposal reads; never grant writes |
| `draft_mapping` | Built in serve | Redacted mapping brief or validated inactive draft for human approval |
| `handoff_bundle` | Built | Local brief, verified scoped path, read-only config and digest manifest |
| `past_routes` | Built | Bounded suggestions from past route shapes, not record data |
| `graph_neighbours` | Built | Bounded links around a record, excluding call-provenance edges |
| `graph_query` | Built | One guarded read-only Cypher statement in a timeout-bounded worker, or a named view (`view`) whose Cypher is returned with the rows |
| `evidence_query` | Built | Dated past paths linking a record, from verified exports |

`graph_path` is bounded breadth-first traversal over Relate neighbour reads, in both directions, excluding `OBSERVED`. Edges are reported in their stored direction. An end may be a key or node type; it returns a shortest path. Equal-hop ties prefer running-image lineage (`ImageTag`/`ImageDigest` without config lineage), then other paths, then config lineage (`Application`/`SYNCED_FROM`). Stable key ordering breaks remaining ties. `alternatives` lists other end keys at that same shortest depth, not longer paths; pass an explicit `Type:key` to select one. Cypher `shortestPath` was a successful spike probe, not the current algorithm. `graph_query` is a separate guarded tool, not a fallback inside `graph_path`.

`graph_neighbours` expands the same neighbour reads around one record (depth 1, at most 2; a bounded limit with a truncation flag), reporting each link's edge type and direction, join key/value, call receipts and source times, plus a Mermaid subgraph; it never traverses `OBSERVED`. `graph_query` runs one Cypher read statement after the EXPLAIN guard accepts the plan: writes, multi-statement input, `LOAD CSV` and every CALL or function outside a small read allowlist are refused before planning, rows are bounded, and the answer says the rows are dated observations of this session. Passing `view` instead of `query` runs one of four named views (`cross-server-links`, `what-each-call-saw`, `unlinked-records`, `change-chain`) and returns its Cypher text with the rows; the same views are listed by `karto views`, the viewer's View select and the static replay. MCP, CLI and live viewer queries return at most 200 rows and flag truncated results as partial; static replay views are precomputed without this row cap.

**Partial paths and hints.** If the start exists but the target is unreachable, the tool returns the longest chain whose steps move strictly closer to the target type in the join rules, with deterministic ties, Mermaid and an exported path. A dangling join names the missing record and its producing server. It means "not fetched in this graph", not "does not exist". The proxy never fetches on a hint; the agent decides. A missing start returns up to ten candidate keys of that type already fetched, without echoing the guess. With no candidates, fetch that type from its producing server.

**Linked, not caused.** Paths show linkage and source-time order, not causation. Missing or unreadable times are `unknown`; call time never substitutes for a source time. The returned `mermaid` depicts stored edge directions with dashed joins. Initialize instructions tell the agent to put it in chat. `question` is optional agent text stored as data, not evidence or an instruction; the proxy never records the final chat wording.

## Session viewer

Both `demo` and `serve` serve the read-only graph viewer on :8765 by default. The AIP light/dark palette gives each node kind its own tint. It shows provenance on hover, highlights answers and fades in new records. The graph draws at its natural size and is never scaled down, so node text stays at 12 px or larger and a narrow window scrolls the graph box horizontally. **Answer only** is on by default; its toggle shows all records. The built Hand off panel provides a current digest badge and copy controls; a failed poll makes the badge neutral/unavailable. Connections and the incident-reset POST are separate protected control routes, not writable graph editing. See [judge walkthrough](../README.md#run-it-judge-route) and [handoff](../README.md#hand-off-to-a-fixing-agent).

## Connections page

Built, not an unstarted add-back. Connection mode selects Direct servers or Gateway (e.g. agentgateway), persisted in SQLite and activated only on Apply. Direct mode shows mapped servers plus Other MCP; Gateway mode shows its URL/auth/Test/route editor and disables only direct tiles whose mapped server is routed by an enabled gateway, while retaining their separate credentials. Enabled unrouted direct tiles remain active and editable, labelled “Direct, not behind the gateway”. The homelab can route Kubernetes/Grafana/Hubble through agentgateway while GitHub reads go through the gateway's `/github-read/mcp` route (CB-13), which injects a read-only repository-scoped GitHub token so no GitHub credential lives in the proxy; a direct GitHub tile with the user's own PAT remains supported outside the homelab. Removing a route or disabling its gateway restores the enabled direct tile on Apply; no server is active both directly and through a gateway. Test groups gateway tools by prefix with explicit mapping assignments, never automatic authorization. Tiles have toggle, URL, auth and bounded Test (`N tools, M mapped · R reads, K writes (denied)`). The canonical [Connections section](../README.md#connections-page) covers 0700 directory/0600 SQLite, seed-once precedence, token set/not-set/empty-keeps/Remove, all-or-nothing serialized Apply, call draining and old join_stats before swapping. Host and Origin protect writes; the admin-token requirement depends on the **viewer bind address**, including 0.0.0.0 inside Docker, not the MCP HTTP bind. Replay tiles are read-only.

## Evidence ledger

The working graph is discarded at incident reset/process end. The ledger retains dated path evidence and metadata in `evidence_root/<run_uuid>/`, not raw results or chat wording.

| Record / file | Written when | Contents |
| --- | --- | --- |
| `answer_path` in `answers.jsonl` | Every graph_path result, including hints | Schema/run identity, redacted question, path/receipts/time order, hints, tied end-key alternatives when present, truncation and file/digest for found or partial paths |
| `path_0001.rl`, `path_0002.rl`, … | Each found or partial path | Redacted path records, edges, ToolCall provenance and LedgerMeta; closed before hashing |
| `join_stats.jsonl` | Reset/process end | Counts per mapping rule and mapping revision |
| `checked.json` | Reset/process end | Record counts, completed call counts and session span; no record data |
| `routes.jsonl` | Answer processing | Route shapes, not record data |
| `handoff/<scope_id>/` | Explicit `handoff_bundle` call | Bounded brief/proposal, verified path copy, read-only config and manifest |
| `write_refused` in `policy.jsonl` | Refused upstream requests | Call ID, server, known name, kind, reason and time; never arguments or resource URIs |
| `fix_scope` in `policy.jsonl` | Freeze and end | Scope ID/generation/run/repository, file/digest, allowed reads, expiry and end reason |
| `action_check` in `policy.jsonl` + `action_check_NNNN.json` | Explicit `action_check` call | Read-only post-action Deployment restart health check (`pass`/`fail`/`unknown`), per-check receipts, SHA-256 digest; mirrored to `handoff/<scope_id>/` when present |
| `session.json` | New incident | Run identity, previous run, redacted reason and time |

Only the proxy writes these records. Answer and policy ledger records carry `schema_version`; exported stores have LedgerMeta. General whole-graph retention is not an available switch; static replay exports fixture snapshots and graph_query uses temporary query snapshots. `evidence_query` reads a derived index rebuilt from these per-run records at startup (kept under the data dir): only an answer whose `path_NNNN.rl` export matches its recorded digest is indexed, and every returned path is labelled a dated observation, not current state. A per-session `evidence.rl` (merged from that session's path files at session close, one writer) is still planned; there is no shared cross-session store. [Retention reasoning](<Decision what the proxy keeps and what it deletes.md>) distinguishes dated mutable observations from current state.

## Safety

Read execution follows the canonical [read-only policy](../README.md#read-only-policy). A scope cannot enable writes. Classification and refusal fail closed; graph capture alone fails open so allowed read results survive capture errors. Live credentials must still be least privilege: annotation trust is not proof about arbitrary server behaviour.

The graph read helper uses pre-execution `EXPLAIN` and rejects a plan whose `query_type` is not `r`; the successful spike removed the execute-and-rollback fallback. `graph_query` uses the same guard and additionally refuses multi-statement input, `LOAD CSV`, and any CALL or function outside a small read allowlist. One writer owns the graph, and reads stay on its thread. YAML defaults are `node_cap: 500` and `query_timeout: 2.0`; override them in proxy YAML. At the cap, graph results and evidence say `truncated: true`, so a missing edge cannot be presented as proof of no relation.

The [credential contract](../README.md#credential-handling) covers name recognition, page custom headers, minimum length, literal-YAML refusal, decoded Basic and exact/escaped/URL/base64 scrubbing, including metadata-header and split-credential limits. Stored tokens never return to the browser. [Connections](../README.md#connections-page) and [incident lifecycle](../README.md#per-incident-sessions) describe protected writes; mapping-draft approval is built. The investigating proxy has no write approval or token issuance. The separate `issue-token` command signs gateway JWTs from verified bundles; `scope-check` can authorize one pod restart outside that proxy.

### Who keeps secrets from the agent

The responsibility table is included here for readers of the spec; the full operational explanation is in the [README](../README.md#who-keeps-secrets-from-the-agent).

| Layer | Responsibility |
| --- | --- |
| Least-privilege credentials | GitHub scopes, Kubernetes RBAC with no get/list/watch on Secrets, Grafana Viewer service account |
| MCP server config | Kubernetes read_only and denied_resources Secret; replay models the Secret-read refusal |
| Optional gateway/policy | Restrict what upstreams can return |
| Optional agent harness | Tool deny lists and secret scanning |
| Proxy | Results pass to the agent unchanged except log reads (`pods_log`, `query_loki_logs`, `query_loki_patterns`: line-bounded, redacted on every returned channel before the agent sees them); redact before graph/ledger, metadata only for log reads, scrub logs, ban Secret mapping, never return stored tokens to the browser |

The entropy heuristic preserves exact proxy-minted run/scope/call IDs, reviewed or shape-constrained Prometheus metric names, and bounded repository paths. It does not exempt arbitrary 32-hex strings, snake_case text or slash-containing values. Explicit credential patterns and registered-secret scrubbing run before these exemptions.

Response redaction is disabled as a general option; there is no global `redact_responses` switch. The deliberate exception ([decision 17](decisions.md)) covers unbounded log reads (`pods_log`, `query_loki_logs`, `query_loki_patterns`), which are line-bounded and redacted before reaching the agent while storing only metadata in the graph. Least privilege and manifest hygiene remain required for non-log fields.

## Demo scenario

The three-question shared graph showcases synthetic fixtures (`demo/shop`) while `--scenario homelab` replays a separate redacted 17-read capture. Real unrelated incidents use separate sessions (`new_session`).

**Question 1: "Is pull request #42 live, and where?"** The replay fetches the PR, gets a missing-Commit hint, lists commits, gets a missing-ImageTag hint, lists pods and finds `PullRequest -> Commit -> ImageTag -> Pod`. The pod namespace says where it runs.

**Question 2: "Why is checkout failing?"** An unknown alert rule UID is discovered by list, then detail supplies pod/namespace/activeAt. The scripted replay already knows the UID and fetches detail directly. `Alert -> Pod -> ImageTag -> Commit -> PullRequest` reuses the earlier records. Source times are merge 10:01, pod start 10:03, alert active since 10:05. It shows linkage, not cause.

**Question 3: "Why does payments keep restarting?"** Events join to the Pod and its image; the last OOMKilled termination precedes the BackOff event. This is observed failure evidence, not proof of every restart's cause.

Additional built examples cover Hubble policy drops, metrics, certificates, storage and config lineage (`Application -> Commit -> PullRequest`); they do not alter frozen evaluation baselines.

## Replay demo

The [judge route](../README.md#run-it-judge-route) needs only `uv` or Docker. Synthetic fixtures (`default`) and recorded capture fixtures (`--scenario homelab`) run through the exact same proxy/mapper/graph/ledger path as live calls. Kubernetes stubs refuse `Secret` reads; write tools stay listed to verify independent write refusal.

Each replay asks three questions, prints ledger paths and handoff, and needs no model or API key. The synthetic replay ends at **25 nodes / 31 edges** (5 reads, 5 answers, 5 paths: 3 found, 2 partial); the `homelab` replay ends at **42 nodes / 49 edges** (17 reads, 7 answers, 7 paths: 6 found, 1 partial). `--no-viewer --exit` provides headless regression; `samples/incident_path.rl` is the committed closed export, and `karto export-static` writes the serverless static viewer.

Real-agent acceptance harnesses (`scripts/agent-acceptance.sh`, `scripts/write-refusal-acceptance.sh`, `scripts/fix-it-acceptance.sh`) run live agent prompts and inspect transcripts + ledgers against offline-tested checkers.

## Approval mode (historical proposal)

This original automatic-join proposal is not the shipped mapping-draft approval workflow. Future suggested-join design only; no `approval_mode` setting or auto-join control is shipped. Reviewed YAML joins operate today. The proposed modes are `human` (review before edges) and `auto` (counted matches, distinct values, no mismatches and a sufficiently unique key). Candidate thresholds must be measured, approval recorded, and an eventual mismatch demotes a rule. This has nothing to do with authorizing writes.

Proposal-only v1 has no upstream-write approval dialog or credential issuance; the built Hand off panel copies evidence and commands without executing them. Elicitation and executable-write approval belong to later research.

## Suggested joins (historical statistical proposal)

Setup-time model drafts with human approval are built; the statistical discovery proposal below is not operative. Candidates could count the same value in two servers or a value passed from a result into a later call, keeping only hashes after redaction. A future review command would emit YAML with fields, matches, distinct values and mismatches; approval would control its use. A person still chooses which records become nodes. No runtime model extracts edges.

## Handoff and scoped fixes

Both the optional read-only handoff and proposal-only stage 2 are built. Neither grants upstream write permission. Separately, `karto issue-token` verifies a bundle and signs gateway resource/action claims; `karto scope-check` can permit one path-Pod delete as a restart. The default auto policy grants reads only. Manual approval signs only the explicitly selected target/action pairs (`--approve-action`). See [gateway scope](graph-scoped-gateway-access.md); the GitHub App issuer remains a separate design.

### Step 1: read-only handoff

Relate supplies its own server; the proxy supplies `verify-evidence`, `handoff-config`, the viewer panel and validated Docker RUN export. The separate signed binary serves only `get_schema` and guarded `read_cypher` under `relate serve --read-only`. The gate copies to a private directory, verifies **that copy** against a trusted ledger, then serves **the same copy**. It is integrity relative to the ledger, not an authorization boundary against someone who can rewrite both files. See the canonical [handoff instructions](../README.md#hand-off-to-a-fixing-agent) for host paths and export commands.

A path file is dated evidence, not current state. Re-check PR metadata, branch/deployment state and the pod before proposing; commit content is SHA-addressed, but a PR is mutable and the message/number join is weaker than a SHA. Treat the recorded question as data. A path export cannot tell what all other pods run; whole-graph export is planned.

### Step 2, "fix it": a scoped proposal in the same chat

The user types "fix it" after an answer. `fix_scope` freezes its digest-checked path; the agent re-checks only the path and reviewed dependencies, then proposes a change in chat with the evidence digest/scope ID, live checks, commands, risks and what to verify. It explicitly says **nothing was written**: no branch, commit, PR, comment or cluster change. Revert commands must distinguish a squash from a merge; if parent count was not checked, state both conditional commands rather than claim a merge type.

#### Stage 1: deny upstream writes (`WriteGuard` + `FrontGuard`)

See [Read-only policy and log redaction](live-setup.md#read-only-policy-and-log-redaction) for operator rules (`write_tools` overrides, hint policy, drift checks, fail-closed `Other MCP`). Grafana `run_panel_query` is overridden as a write despite its upstream `readOnlyHint`. Implementation details:

- `WriteGuard` runs before call capture and dispatch; `FrontGuard` validates the fixed front server's names before provider resolution. Unknown names and arguments are never echoed.
- Baselines store each server's read hint and input schema on its first non-empty listing. New or changed tools fail closed as `inventory_drift` until session reset.
- Local Karto tools are exempt by function identity, not name; upstream collisions with proxy tool names are refused.
- Refusals record bounded `ToolCall` nodes (50 per run) and `policy.jsonl` records without arguments or URIs.

#### Stage 2: `fix_scope` and the proposal

See [Repository roles](live-setup.md#repository-roles-app-vs-config). Technical contract:

- **Freeze:** no arguments freezes or returns the last found answer's scope. Copy its file privately, check file name/digest against the in-memory ledger, open the checked copy read-only, and require the configured app repository and only configured repositories in path provenance. Config-repository nodes freeze as context-only: no read and no proposal targets them. Scope ID plus generation re-checks an existing scope; stale pairs refuse, never resurrect it.
- **Repository from startup:** only reviewed owner/repo-addressed GitHub methods pass. Query/search tools, foreign repositories and GitHub resources/prompts refuse even before a scope. Returned foreign mapped records do not qualify the graph. Keys are repository-qualified (`owner/repo#number`, `owner/repo@sha`); `repo` and `base_ref` supply the evidence, and unqualified old paths cannot freeze.
- **Exact reads:** the path PR's get/get_commits/get_files/get_diff; path commits and their `^1` parents; PR-listed commit SHAs; file contents only for filenames learned from the PR's structured get_files records, at path commits/first parents/base ref; exact path pod name/namespace and Alert rule_uid with operation=get. Raw patch text and commit changes cannot widen file access. Rule UID is now mapped. No `^2` probe is admitted by v1.
- **Denied reads:** unrelated list/search, pod/alert, generic SQL/HTTP, Other MCP, resources/prompts, unknown argument overrides (including Kubernetes context/cluster/workspace) and other repositories. Pre-scope context cannot be taken back.
- **Lifetime:** new answer, new_session, POST reset, Apply, process end or 30-minute expiry ends scope. Reads then resume the investigation policy, including the configured repository pin; writes remain refused. In-flight invalidation is checked before evidence can widen dependencies.
- **Acceptance:** fix-it-acceptance sends two messages to one Claude process and proxy, then proves scope use, allowed read, zero writes/out-of-scope upstream reads and an explicit nothing-written proposal. Unit tests cover digest failure, provenance, no answer, stale generation, expiry/reset and bypass/race cases.

#### Later (future work)

None of these is in v1:

- Executable **draft** content-restore PRs, after a separate fidelity/precondition spike. github-mcp-server has no revert or three-way merge tool; a text restore is not generally a revert. The earlier design review, sections C/F/G, retains the constraints: one repo/PR, bounded complete regular UTF-8 file set, frozen blobs/base/parent/paths, disclosure, intent/outcome records and proposal fallback before writes if a precondition fails.
- GitHub comment actions, viewer write approvals or elicitation for writes. The separate gateway issuer already supports auto action allowlists; this does not enable proxy writes. A client's/hook's answer is not proof of a human click.
- Per-scope GitHub App tokens, which limit repository access but not a write to one PR.
- Fix proposals that target the config repository (v1 freezes config nodes as context-only only).

Open questions separates built v1 limits from that later research.

## Evaluation

Two illustrative replay studies are complete, not general accuracy or causation claims. Round 1: 60 Sonnet runs, proxy 30/30 versus direct 29/30 correct endpoints. Round 2: 130 runs; large Sonnet 30/30 versus 23/30, large Haiku 16/20 in both arms, and lean small-world proxy 28/30. Proxy runs remained slower and more token-heavy overall; declared-pair penalties include identifier-format errors. The [evaluation report](evaluation.md) preserves every result and limitation, including deletion of raw transcripts after review. Later features and repairs require a new pinned evaluation; route-hint savings are unmeasured.

## Production notes

The current tool is single-user, next to one agent, not a production shared graph service. A team setup needs gateway sign-in/per-user policy, one process/port per agent investigation, evidence access control/partitioning/retention/encryption and tested runtime isolation. Shared cross-session evidence is future work and must not expose another user's credential-visible slice.

Graph capture alone fails open; write classification/refusal remains fail closed. Capture currently happens in middleware, not a shipped return-first queue; queueing is a possible latency mitigation. Relate's first release was 9 Nov 2026, and contest rules exclude sensitive, regulated or production data.

A future per-incident sandbox could run `serve --stdio --no-viewer` (no viewer port), keep evidence on a volume and test relate-db under gVisor. Executable credentials are not provided by the investigating proxy; the separate gateway JWT flow can grant one scoped restart. The live demo instead runs a MacBook proxy with incident resets.

| Placement | Credentials | Graph identity / isolation |
| --- | --- | --- |
| Proxy directly behind agent | Templates or owner-only SQLite tokens; optional gateway manages downstream auth | One process/run UUID, all HTTP clients share; separate agent processes/ports |
| Proxy behind gateway | Proxy may hold downstream credentials | Backend protocol session churn does not stop accumulation; shared users can mix without separate processes |
| Middleware inside gateway (future) | Gateway | Would need the gateway's trusted per-user isolation; not built |

Passing OAuth identity through a gateway remains to be verified. The ledger is an audit trail, not write permission. The built gateway checker enforces its scoped JWT; a fixing agent with separate upstream credentials could bypass that boundary.

## Non-goals

- No general conversion of every MCP result into a graph; unmapped records add nothing.
- No model-extracted runtime edges or graph algorithms.
- No reloaded/shared graph presented as current state. Whole-graph dated snapshots remain planned.
- No remediation or upstream writes; v1 proposes for a person.
- No automatic fixer dispatch: the built handoff bundles evidence and copies target commands; execution stays outside the proxy.

## Alternatives and positioning

| Tool | Mechanism | Difference |
| --- | --- | --- |
| [Graphiti](https://github.com/getzep/graphiti) | LLM entities/edges from episodes, persistent validity windows | Explicit ingestion/model joins; better for free text. |
| [Rippletide](https://www.rippletide.com/developers/context-graph-for-agents) | Agent remember/relate calls | Agent chooses facts and spends tokens. |
| [PuppyGraph](https://www.puppygraph.com/blog/mcp-knowledge-graph) | Graph over existing stores | Does not build from live MCP tool results. |
| [AnythingMCP](https://anythingmcp.com/guides/knowledge-graph-mcp) | Gateway learns shape/keys, keeps hashes | Chaining hints rather than actual records; Karto uses reviewed YAML joins. |
| [mcpgraphy](https://github.com/hemanth1999k/mcpgraphy) | Graph of call behaviour in SQLite | Behaviour traces rather than domain entity data. |
| Anyshift, Traversal, Chronosphere, AWS DevOps Agent | Always-on infrastructure connectors | Full ingestion rather than an on-demand fetched MCP slice. |

Automatic zero-token capture paired with reviewed deterministic joins is the core distinction. Partial coverage is an inherent trade-off: a path only connects records the agent actually fetched. Email-based joins are omitted to avoid retaining personal data.

**Why per-session:** mutable infrastructure state plus partial coverage makes a standing cache misleading. Redacted dated observations survive only on answer paths; `evidence_query` surfaces them strictly as dated observations. See [Decision: what is kept vs deleted](<Decision what the proxy keeps and what it deletes.md>).

## Open follow-ups and verification gates

| Gate / follow-up | Status / scope |
| --- | --- |
| Relate upserts, BFS paths, read-only `EXPLAIN`, `.rl` export/digest check | Implemented and tested (`karto spike`, `tests/test_samples.py`) |
| FastMCP middleware + per-process session isolation | Implemented (`new_session`, `POST /api/session/new`) |
| Scoped write execution (`agentgateway` + `scope-check` + `contrib/fixer-issuer`) | Implemented for Deployment `restart` (`/scoped/mcp`) and GitHub single-PR fix (`/scoped/github`); Kargo promotion remains open |
| Bounded/redacted log reads (`pods_log`, `query_loki_logs`, `query_loki_patterns`) | Implemented (`metadata`-only evidence, on-path Pod scope restriction) |
| Post-action verification (`action_check`) | Implemented (read-only settle wait + digest-checked `action_checks.jsonl`) |

## Sources

- [relatedb/relate](https://github.com/relatedb/relate)
- [GitHub MCP](https://github.com/github/github-mcp-server), [Kubernetes MCP](https://github.com/containers/kubernetes-mcp-server), [Grafana MCP](https://github.com/grafana/mcp-grafana)
- [Fixture source references](../fixtures/README.md) · [Concept & roadmap](concept-and-roadmap.md)
