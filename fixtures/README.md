# Fixtures

These files are MCP tool results in the wire shape an MCP server returns:
`{"content": [{"type": "text", "text": "..."}]}`, optionally with a
`structuredContent` object. Most files are **PROVISIONAL**: their shapes were
built from the upstream source files named below, not captured from a live
server. The four `kubernetes/resources_*.json` files are a **real capture**
(17 Nov 2026, reviewed and redacted) from the homelab
[kubernetes-mcp-server](../docs/live-setup.md#live-mode-karto-serve-and-compose): the Argo CD
Application `mcgp-demo` and the Kargo Stage, Freight and Promotion records.
Both envelopes of each captured file carry the full objects (unlike
`pods_list`, whose `structuredContent` is compact rows); the mapping uses the
structured object for `resources_get` and the text envelope for
`resources_list`.

No real credentials are present. The only token-shaped values are planted
`ghp_...` strings used by the redaction tests (a commit message and a pod env
var). Literal env values in pod specs are returned by real servers too, and the
cure is manifest hygiene (`secretKeyRef`) plus least privilege, not the proxy.

## Demo data

- Repository `demo/shop`, pull requests #40 through #44, all merged.
- PR #42, "checkout: new tax rounding", `merged_at` `2026-11-15T10:01:00Z`.
  Its merge commit is `1c1c15b53360a54ddf089e56e7153f1ad769fa10`, whose message
  is `checkout: new tax rounding (#42)`. The PR `head.sha`
  (`7d2e9f0a...`) is the branch tip, **not** the merge commit; v2.1.0 exposes no
  merge commit SHA on the PR.
- `list_commits` returns five commits with messages ending `(#40)` .. `(#44)`.
  The `Commit -> PullRequest` link is derived from that message convention.
- Synthetic kind-style fixture namespaces `shop` (checkout, cart, catalog, payments) and
  `staging` (checkout, cart). The `shop` checkout pod starts at
  `2026-11-15T10:03:00Z` and runs the PR #42 merge commit. The `staging`
  checkout pod reuses the pod name and runs a different commit.
- `CheckoutHigh5xx` is firing with `activeAt` `2026-11-15T10:05:00Z` for
  `namespace=shop, pod=checkout-7f9c`; the rule sets `for: 0s`, so `activeAt`
  is the firing start. A second, unrelated `PrometheusConfigReloadFailed`
  alert has `activeAt` `2026-11-15T10:20:00Z`.

## Container failures and Events (17 Nov 2026)

Live read-only `pods_list_in_namespace` and `pods_get` calls through an isolated
in-memory ProxyRuntime confirmed `status.containerStatuses[0]` and
`spec.containers[0].resources.limits.memory`. The existing Kubernetes connection
was loaded from SQLite with `mode=ro`; credentials stayed in memory, and only
redacted outputs were saved in a private temporary directory. The initial
`events_list` call was RBAC-denied. After the coordinator confirmed separately
approved read access, both `events_list` and core/v1 `resources_list` succeeded
with no recent Events: `# No events found` plus `{columns, items: []}`, and
`[]` plus `{items: []}`, respectively. No Events were created for this capture.
The server reported an empty version in its handshake; the live MCP Pod image
is pinned to v0.1.3 (digest `6347155616c49c78512114500688b50d275ddde7597b6a38cefe6f40a8c42c16`).
Its `limit`/`continue` tool arguments also match that tag's pagination source.

The failure fixtures are **synthetic, source-derived**, not captures of a live
OOM. `pkg/kubernetes/events.go` and `pkg/toolsets/core/events.go` at
kubernetes-mcp-server v0.1.3 define the compact Event envelope: YAML carries
`Namespace`, Go `Timestamp.String()`, `Type`, `Reason`, nested
`InvolvedObject.apiVersion/Kind/Name`, and `Message`; structured rows flatten
`InvolvedObject` to `Kind/Name`. Neither envelope carries Event name/uid, count
or first/last timestamp fields. The mapper uses the YAML and an explicit
namespace/Pod/reason **summary identity**: repeated same-reason observations
merge, and only the selected timestamp is recorded as `event_time`. Upstream
prefers a nonzero `eventTime` to `series.lastObservedTime`, so this compact
timestamp does not reliably mean the last observation.

Full Pod-only Event resource reads retain namespace/Event-name identity,
count and first/last timestamps. The resource fixtures below use core/v1
Events; tests also exercise `events.k8s.io/v1` (`regarding`, `note`, `eventTime`,
`series.count/lastObservedTime`). All Event messages are redacted before mapping
and bounded to 1,000 characters. Nothing infers missing counts or timestamps.

The payments Pod's identity, UID, image and start time remain unchanged. Only
its first-container status changes: 7 restarts, `CrashLoopBackOff`, last
termination `OOMKilled` / exit 137 at 10:06. Warning events show OOMKilling at
10:06 and BackOff at 10:07. Other existing fixture identities and frozen
evaluation links are untouched.

## Files

| Fixture | Upstream tool | Shape |
| --- | --- | --- |
| `github/list_pull_requests.json` | `list_pull_requests` | text-only bare JSON array of `MinimalPullRequest` |
| `github/pull_request_read_42.json` | `pull_request_read` (`method=get`) | `MinimalPullRequest` object, text + `structuredContent` |
| `github/get_commit.json` | `get_commit` (`detail=stats`) | `MinimalCommit` object, text + `structuredContent` |
| `github/get_commit_secret.json` | `get_commit` (`detail=stats`) | `MinimalCommit` with a planted `ghp_` token in `commit.message` |
| `github/get_commit_config.json` | `get_commit` (config lineage) | `MinimalCommit` for the config repository `alterminder/homelab`: the Application's sync revision (`b291db73…`), message `(#17)`, one file that lowered checkout's memory limit |
| `github/pull_request_read_17_config.json` | `pull_request_read` (`method=get`, config lineage) | `MinimalPullRequest` #17 in `alterminder/homelab`, "mcgp-demo: lower checkout memory limit to 128Mi", merged into the config commit |
| `github/list_commits.json` | `list_commits` | text-only bare JSON array of `MinimalCommit` (`detail=none`) |
| `kubernetes/pods_list.json` | `pods_list` | YAML text (six Pods) + compact-row `structuredContent` |
| `kubernetes/pods_list_in_namespace.json` | `pods_list_in_namespace` | YAML text (four `shop` Pods) + compact-row `structuredContent` |
| `kubernetes/pods_get.json` | `pods_get` | full Pod `structuredContent` + YAML text |
| `kubernetes/pods_get_payments.json` | `pods_get` | synthetic existing payments Pod with OOM termination and CrashLoopBackOff |
| `kubernetes/pods_log_payments_previous.json` | `pods_log` (`previous=true`) | synthetic plain-text OOM crash logs for `shop/payments-9a1b` container `payments` with one fake Bearer token and one planted fake `ghp_` token on the same debug line, both redacted by the proxy |
| `kubernetes/pods_log_payments.json` | `pods_log` (`previous=false`) | synthetic plain-text current-container logs for `shop/payments-9a1b` restart 7 with one fake Bearer token and one planted fake `ghp_` token on the same debug line, both redacted by the proxy |
| `kubernetes/pods_log_checkout.json` | `pods_log` | synthetic plain-text logs for `shop/checkout-7f9c` container `checkout` |
| `kubernetes/events_list.json` | `events_list` | source-derived compact Warning OOMKilling/BackOff summaries; YAML nested object, structured flattened object |
| `kubernetes/resources_get_event.json` | `resources_get` | synthetic full core/v1 Pod Event with name/uid, count, first/last timestamps |
| `kubernetes/resources_list_events.json` | `resources_list` | synthetic full core/v1 Pod Events as YAML text + structured items |
| `kubernetes/secret_get.json` | none: fed directly to the mapper's Secret-ban tests | YAML mapping for a Kubernetes Secret; no stub code path serves it (see below) |
| `kubernetes/resources_get_application.json` | `resources_get` | **real capture (17 Nov)**: Argo CD Application `mcgp-demo` (ns `argocd`), full object as text and `structuredContent` |
| `kubernetes/resources_list_stages.json` | `resources_list` | **real capture (17 Nov)**: Kargo Stage `checkout` (ns `karto`), full objects in the text envelope and `structuredContent.items` |
| `kubernetes/resources_list_freights.json` | `resources_list` | **real capture (17 Nov)**: Kargo Freight records (ns `karto`) with `images[].tag` app commit SHAs |
| `kubernetes/resources_list_promotions.json` | `resources_list` | **real capture (17 Nov)**: Kargo Promotion records (ns `karto`) with `spec.stage`/`spec.freight` |
| `grafana/alerting_rules_read_checkout.json` | `alerting_rules_read` (get) | `alertRuleDetail` object with one firing instance |
| `grafana/alerting_rules_read_unrelated.json` | `alerting_rules_read` (get) | unrelated firing rule |
| `grafana/alerting_rules_read_list.json` | `alerting_rules_read` (list) | text-only compact JSON array of `alertRuleSummary` (both rules, no alert instances) |
| `registry/list_image_tags.json` | `list_image_tags` | FastMCP JSON: bare array text + `{"result": [...]}` structured wrapper; one synthetic tag record |
| `registry/get_image_info.json` | `get_image_info` | record as text and `structuredContent`: manifest digest, media type, created, OCI revision/source labels |
| `kubernetes/pods_top.json` | `pods_top` | kubectl-top table text + `{columns, items}` aggregates for the four `shop` Pods (see below) |
| `grafana/query_prometheus_memory.json` | `query_prometheus` (instant) | envelope whose text keys the JSON result payloads by evaluation instant |
| `grafana/query_loki_logs_payments.json` | `query_loki_logs` | raw `QueryLokiLogsResult.data` entries (not a wire envelope): synthetic Loki history for `shop/payments-9a1b` across restarts 6→7 (two OOM crashes) plus one checkout error line, with fake Bearer token lines redacted by the proxy |
| `grafana/query_loki_patterns_payments.json` | `query_loki_patterns` | raw pattern list (not a wire envelope): log-derived patterns for the payments streams, one carrying the fake Bearer token (redacted by the proxy) |
| `kubernetes/resources_get_certificate.json` | `resources_get` | full cert-manager `Certificate` (cert-manager.io/v1) object as text and `structuredContent` |
| `kubernetes/post_fix_checkout_restart.jsonl` | `--restart-log` | synthetic one-line post-fix restart state (`shop/checkout-7f9c`, `deleted_at` `2026-11-15T10:15:00Z`, `mode: pass`) read by the Kubernetes and Grafana stubs for replay scenario `10-did-the-fix-work` |
| `replay/scenarios/06-seen-before-bm25/seed_evidence/.../handoff/.../brief.md` | `evidence_query` seed | synthetic fix brief derived on `2026-11-24` from scenario `02-oomkill-crashloop` (`synthetic_seed: true` in `manifest.json`), citing only observations recorded in run 02 (no unobserved Prometheus metrics) |
| `kubernetes/resources_get_volume.json` | `resources_get` | full Longhorn `Volume` (longhorn.io/v1beta2) object as text and `structuredContent` |

## Hubble policy-drop example (provisional)

`hubble/flows_query.json` and `hubble/flows_summary.json` are synthetic outputs of the separate read-only server in `contrib/hubble-mcp/`, not live captures. They record three `POLICY_DENIED` drops from `shop/checkout-7f9c` to `shop/payments-9a1b:8080`, with Cilium-reported `egress_denied_by: [shop/deny-payments]`, first seen 10:10 and last seen 10:12 on 15 Nov. The example reuses the Cut 5 `kubernetes/pods_get_payments.json` Pod, including its image and container failure status; no alternate payments Pod overrides that evidence, and all frozen evaluation identities are unchanged. The Hubble replay clock is fixed at 10:12, so `since` filters stay deterministic.

The underlying fields follow Cilium/Hubble v1.20.4 `api/v1/flow/flow.proto` (`Flow.time`, `verdict`, `drop_reason_desc`, `traffic_direction`, endpoint `namespace`/`pod_name`/`labels`, `l4.TCP` ports and `egress_denied_by`/`ingress_denied_by`). Hubble's `jsonpb` printer emits one `GetFlowsResponse` per line and uses protobuf snake-case field names. The standalone server normalizes those responses to a bounded list; FastMCP returns JSON list text and a `result` wrapper in structured content, and the graph mapping reads the list text. The denied-policy name is deliberately reported, not inferred from the drop reason.

Run `uv run python scripts/hubble-example.py` for both Flow endpoint paths, or add `--viewer --port 8766`. It does not add a question to the main demo or frozen evaluation.

## Registry image records (captured 18 Nov 2026)

`registry/list_image_tags.json` and `registry/get_image_info.json` are the
**real output shape** of the separate read-only server in
`contrib/oci-registry-mcp/`, captured 18 Nov 2026 from a local run against a
throwaway registry container (`ghcr.io/project-zot/zot-minimal-linux-amd64` on
`127.0.0.1:5555`, image pushed with `skopeo copy --format oci` from a scratch
build carrying both `org.opencontainers.image.*` labels). No writes to
`registry.alter.lab` were made. The fixture **values** are the synthetic demo's
frozen identities: repository `ghcr.io/demo/shop-checkout`, tag and
`org.opencontainers.image.revision` label the PR #42 merge commit
`1c1c15b53360a54ddf089e56e7153f1ad769fa10`, and the digest the `pods_list`
fixture's `imageID` `sha256:c7761e58969f7edd498186641b2021e8477e1bcd230de4cf3435242da4a40d14`
(the manifest digest, not the config digest). `created` sits between the merge
(10:01) and the pod start (10:03). `tests/test_oci_registry_server.py` runs the
server against a fake Distribution API and asserts its records keep exactly
these envelope shapes. Only the two `org.opencontainers.image` provenance
labels leave the server; `created` is normalised to second-precision
UTC. The repository lists one tag in this synthetic set.
## Metric observations and CRD fixtures (provisional)

`kubernetes/pods_top.json`, `grafana/query_prometheus_memory.json`,
`kubernetes/resources_get_certificate.json` and
`kubernetes/resources_get_volume.json` are synthetic, source-derived (not live
captures). They back the three scripted examples
(`scripts/metrics-example.py`, `scripts/certificate-example.py`,
`scripts/longhorn-example.py`) and touch no existing fixture identity. Their
shapes follow these upstream sources:

- **containers/kubernetes-mcp-server v0.1.3** — `pkg/toolsets/core/pods.go`
  (`pods_top` tool at :161, handler at :442). The text block is the kubectl-top
  table (`metricsutil.NewTopCmdPrinter`, per-container rows and a totals row;
  the column names are pinned by upstream's own `pkg/mcp/pods_top_test.go:106`)
  and the structured content is `{columns: [Namespace, Name, CPU, Memory],
  items}` with CPU/Memory aggregated over containers (test `:125`). The result
  carries **no observation timestamp**, so its Metric samples record no source
  time (the viewer card reads "sampled at call time"); the call time is kept
  only as the separately labelled `observed_at` and the call-time bucket in the
  key identifies the fetch.
- **grafana/mcp-grafana v2.3.0** — `tools/prometheus.go` (`query_prometheus` at
  :272, `QueryPrometheusResult{Data model.Value}` at :88) and the wire-format
  note in `ui/mcp-apps/app/parsePrometheusResult.ts`: an instant query is
  `{"data":[{"metric":{…},"value":[<unix seconds>,"<value>"]}]}` with **no
  `resultType`**; matrix entries carry `values` and scalars a bare pair, and
  neither is mapped. The fixture keys one result payload per evaluation
  instant and the replay stub selects by the `endTime` argument. The
  `prom_instant_row` transform validates the sample shape (non-empty
  namespace/pod/`__name__` labels, a two-element sample with a finite
  timestamp and a non-empty string reading) and skips malformed samples
  without aborting their siblings. Only the
  `container_memory_working_set_bytes` and `container_cpu_usage_seconds_total`
  series map; a free-form or aggregated series is never mapped.
- **cert-manager v1.21.3** —
  `pkg/apis/certmanager/v1/types_certificate.go`: `spec.secretName` (:253),
  `spec.dnsNames` (:224), `status.conditions` with
  `type/status/reason/message` (:738–:756) and `status.notBefore`,
  `status.notAfter`, `status.renewalTime` (:683–:694). The fixture's Ready
  condition is deliberately not the first list entry. `secretName` survives
  redaction only as a bounded Kubernetes object name (a secret *reference*;
  the Secret object itself stays banned), and `dnsNames` are bounded to
  10 names of at most 253 characters.
- **Longhorn v1.13.0 (`longhorn.io/v1beta2`)** —
  `k8s/pkg/apis/longhorn/v1beta2/volume.go` in longhorn-manager:
  `VolumeSpec.size` (int64, JSON string-encoded, :326),
  `VolumeStatus.state/robustness/kubernetesStatus` (:470–:487),
  `KubernetesStatus.namespace/pvcName/workloadsStatus` (:283–:296) and
  `WorkloadStatus.podName/podStatus/workloadName/workloadType` (:303–:309);
  robustness is `healthy`/`degraded`/`faulted`/`unknown` (:21–:24). Volume
  names follow Longhorn's `pvc-<id>` convention. The derived PVC node comes
  only from `status.kubernetesStatus`; a Volume without it maps no PVC.

## Upstream sources and versions

### github/github-mcp-server v2.1.0 (published 2026-11-03)

The fixtures target the tagged **v2.1.0** tools, not the older v0.19.0
`get_pull_request` tool. v2.1.0 consolidates PR reads into `pull_request_read`
and trims every payload to `Minimal*` structs.

- `pkg/github/pullrequests.go`
  - `pull_request_read` (tool name at line 74) dispatches on `method`. Only
    `method=get` returns a `MinimalPullRequest` with a root `number`; the other
    methods (`get_files`, `get_diff`, `get_comments`, `get_reviews`, ...) return
    arrays or objects without a root `number`, so the mapping creates no
    PullRequest record for them.
  - `list_pull_requests` (line 1579) builds its result with
    `utils.NewToolResultText(string(r))`, where `r` is `json.Marshal` of the
    `[]MinimalPullRequest` slice: the **text block is a bare JSON array**.
- `pkg/github/repositories.go`
  - `get_commit` (line 66) converts to `MinimalCommit` and returns the object as
    both text and `structuredContent`. `detail=stats` adds `stats` and `files`
    (no `patch`); `detail=none` omits both; `detail=full_patch` adds `patch`.
  - `list_commits` (line 239) builds its result with
    `utils.NewToolResultText(string(r))` over `[]MinimalCommit`: again a bare
    JSON array in the text block.
- `pkg/github/minimal_types.go`
  - `MinimalPullRequest` (line 713) has `number`, `title`, `state`, `merged`,
    `merged_at`, `head`/`base` (`MinimalPRBranch` with `sha`), and `user`
    (`MinimalUser`). It has **no `merge_commit_sha`**.
  - `MinimalCommit` has `sha`, `html_url`, `commit` (`MinimalCommitInfo`:
    `message`, `author`, `committer`), `author`/`committer` (`MinimalUser`),
    and optional `stats`/`files`. `MinimalUser` is `{login, id, profile_url,
    avatar_url}`; `MinimalCommitAuthor` is `{name, email, date}`;
    `MinimalCommitFile` is `{filename, status, additions, deletions, changes}`
    plus `patch` only at `detail=full_patch`.
- `pkg/github/consolidated_pull_request_types.go`
  - `pullRequestReadOutputSchema` is a union: `MinimalPullRequest` for `get`,
    array variants for the file/commit/review/comment methods.

**Merge linkage (`MERGED_VIA`).** Because v2.1.0 exposes no merge commit SHA on
the PR, the `Commit -> PullRequest` edge is a **join** on the PR number parsed
from the commit message (the `pr_number` transform), not a mapped edge. The
transform recognises exactly two first-line conventions:

- squash: `... (#N)` at the end of the first line;
- merge commit: `Merge pull request #N from <owner>/<branch>` as the whole
  first line — non-empty owner, branch one whitespace-free token (slashes
  allowed); trailing prose invalidates the form.

The join is `Commit.pr_number -> PullRequest.number`. The `MERGED_VIA` edge is
created only when the PullRequest carries a non-empty `merged_at` timestamp;
the `merged` boolean alone is not evidence. An open or closed-but-unmerged PR
never links. Rebase merges give no link. This message/number evidence is weaker
than a SHA; see the canonical [GitHub merge rule](../docs/design/spec.md#github-merge-link).

**List envelope decision.** The real v2.1.0 list handlers return both the text
block (bare array) and a typed structured projection
(`structuredListPullRequestsOutput` / `structuredListCommitsOutput`, itself an
array). The Go SDK can carry an array as `structuredContent`, but the ordinary
Python FastMCP `ToolResult` guard only accepts dict-or-None
(`fastmcp/tools/base.py` declares `structured_content: dict[str, Any] | None`).
The replay stubs therefore emit the array `structuredContent` with the
`ToolResult.model_construct` probe pattern, which bypasses only that object-only
guard. The fixture files themselves carry the **text block only** (the bare JSON
array the real server writes); the stubs add the matching array
`structuredContent` at runtime so the envelope matches the real server. The
list mappings set `source: text` and map the bare array, so the redundant
structured projection does not affect mapping. Single object tools
(`get_commit`, `pull_request_read` get) keep a dict `structuredContent` and map
from it.

### Provisional policy evidence (Cut 6b)

`kubernetes/resources_get_ciliumnetworkpolicy.json` and
`resources_list_ciliumnetworkpolicies.json` model the v0.1.3 full-object get and
YAML-list/compact-row envelopes. They are not live captures. The policy
`shop/deny-payments` selects checkout, permits egress to catalog and explicitly
denies egress to payments,
matching the existing Hubble denial scenario without changing frozen Pod,
Flow, Commit or PR identities. The separate Hubble example reads this object
and produces Flow → Policy (`DENIED_BY`) as well as both Flow → Pod paths.
Names reported without a namespace cannot join; no policy is synthesized from
a drop verdict alone. Rule counts include allow and deny entries across `spec`
and `specs`; selector summaries include each rule's selector, not Cilium's
effective policy.

### containers/kubernetes-mcp-server v0.1.3

- `pkg/toolsets/core/pods.go`
  - `pods_list` and `pods_list_in_namespace` run with `list_output: yaml`.
    The text block is the YAML serialization of the full Pod list;
    `pods_get` always uses `output.Yaml.PrintObjStructured(ret)`.
- `pkg/toolsets/core/apps.go` (`tableAppStructured`)
  - For list tools the structured content is **always replaced with compact
    table rows** (`{columns, items}` keyed by column name: Name, Namespace,
    Status, Age, Labels, apiVersion, kind). The compact rows carry no image and
    no start time.
- `pkg/output/output.go`, `pkg/api/toolsets.go`
  - `NewToolCallResultFull` carries both text and `structuredContent`. For a
    single object (`pods_get`) the structured value is the full object.

The list fixtures include **both** the full YAML text and the compact-row
`structuredContent`, matching the real envelope. Because the compact rows lack
the image tag and start time, the list mappings deliberately set
`source: text` and map the full YAML objects. `pods_get` keeps the full-object
`structuredContent` path (the default `source`). The YAML indentation is
PyYAML's, not `sigs.k8s.io/yaml`'s; field names and values are the real shape.

**Denied Secret reads (the recommended config).** The stub models the setup we
recommend for a real deployment: `read_only = true` and `denied_resources`
containing `Secret`. Every read of kind Secret (`v1/Secret`, any namespace,
`resources_get` and `resources_list`) is refused with the real shape and
message: `isError: true`, one text block,
`failed to get resource: Get "<url>": resource not allowed: /v1, Kind=Secret`
(`failed to list resources: ...` for lists). Source (kubernetes-mcp-server
v0.1.3):

- `pkg/config/config.go:294-295` defines `DeniedResources` (the
  `denied_resources` key at `:463`); `pkg/config/schema.go:45-60`
  (`IsDeniedResource`) matches apiVersion and kind (an empty kind denies the
  whole group/version).
- `pkg/kubernetes/accesscontrol_round_tripper.go:182-183` refuses every
  cluster API request whose GVK is denied with `resource not allowed: <gvk>`.
  The check runs for `resources_get`, `resources_list` and every other
  cluster-reading tool (`pods_*`, events, ...), so those cannot return Secret
  objects either.
- `pkg/toolsets/core/resources.go:408` wraps the error as
  `failed to get resource: %w` (`resources_get`), `:365` as
  `failed to list resources: %w` (`resources_list`).
- `pkg/mcp/mcp.go:766-773` turns the error into one `isError: true` text block
  carrying the message.
- `api_resources_list` silently omits denied kinds from discovery
  (`pkg/toolsets/core/resources.go:291`, `:303-322`); the Kiali tools enforce
  the same list directly (`pkg/toolsets/kiali/tools/denied_resources.go:64-78`,
  `:125`).
- The GVK string is discovery-canonical: `/v1, Kind=Secret`. Upstream's own
  tests assert exactly this message (`pkg/mcp/resources_test.go:192-193`,
  `:485-486`).

The URL host in the refusal is a stand-in for the apiserver the real server
calls; the path is the real request path. A real server with `read_only = true`
registers no write tools at all, while the replay stub keeps its write stubs so
the proxy's own write refusal can be demonstrated (they only append to the
write log if that refusal ever fails).

Refusal depends on the requested kind (`apiVersion` `v1`, `kind` `Secret`),
not the name: every other `resources_get` request gets the real not-found
shape — `isError: true`, `failed to get resource: <plural> "<name>" not
found`, and the Kubernetes Status `{"code": 404, "reason": "NotFound"}` as
`structuredContent` (`pkg/mcp/resources_test.go:427-443`). No stub code path
serves the Secret fixture. A real server answers a kind outside discovery with
a kind-match error (`no matches for kind ...`); the replay gives unknown kinds
this same not-found shape, and writes the plural as `lower(kind) + "s"` where
the RESTMapper supplies the real one.

**What `denied_resources` does not stop.** In a real cluster other v0.1.3
tools can still surface Secret data even with `Secret` denied: `pods_exec` can
read mounted secrets and env if it is enabled (no `readOnlyHint`, so
`read_only` filtering drops it, `pkg/mcp/mcp.go:69-73`; a denied Secret GVK
does not block a Pod exec request), Event objects can carry Secret references
and messages (`pkg/kubernetes/events.go:18-57`), and pod specs and logs can
contain literal credentials. The replay does not refuse those: blanket
Pod/Event refusals would diverge from upstream, and the guards there are RBAC
and manifest hygiene.

### grafana/mcp-grafana v2.3.0

- `tools/loki.go` registers `query_loki_logs` (`datasourceUid`, `logql`
  required; `limit` default 10 max 100 upstream — the proxy enforces its own
  200/1,000 bounds; `direction` default `backward`, newest first;
  `startRfc3339`/`endRfc3339` default to the last hour). The result is one
  JSON text payload: `{data: [{timestamp, line, labels, ...}], metadata:
  {linesReturned, maxLinesAllowed, resultsTruncated, ...}, hints}`. The replay
  stub serves the payments/checkout streams from the fixture above and a
  `count_over_time` instant sample; the proxy drops labels/hints and keeps
  redacted `line` + `timestamp` only. `query_loki_patterns` returns
  `{pattern, totalCount, level}` rows (log-derived text; bounded and redacted
  by the proxy). `query_loki_stats` returns `{streams, chunks, entries,
  bytes}` index counts; `list_loki_label_names`/`list_loki_label_values`
  return label strings — none of these carry log lines.
- `tools/alerting.go` registers `alerting_rules_read`.
- `tools/alerting_manage_rules_types.go` `ManageRulesReadParams`: `operation`
  is `list`, `get` or `versions`. `list` filters are `folder_uid`,
  `rule_group`, `rule_limit` (default and max 200), `label_selectors`
  (Prometheus selectors on rule labels, AND), `limit_alerts`,
  `search_folder`, `search_rule_name` (partial, case-insensitive), `states`
  (firing, pending, normal, recovering, nodata, error), `rule_type`
  (alerting, recording) and `matchers` (alert instance labels). A
  `datasource_uid` lists datasource-managed rules instead.
- `tools/alerting_manage_rules_handlers.go` `listGrafanaRules` and
  `convertRulesResponseToSummary` return `[]alertRuleSummary`: `uid`, `title`,
  `state`, `health`, `folder_uid`, `rule_group`, `for`, `last_evaluation`,
  `labels`, `annotations` (all `omitempty` except `title`; `type` is not set
  for Grafana-managed rules, and `for` is dropped for a 0s hold). The labels
  are the rule labels with the internal `__alert_rule_*` labels removed. A
  summary carries **no alert instances**: no instance labels such as
  `namespace` or `pod`, and no `activeAt`. `json.Marshal` writes a nil slice
  as `null`, so an empty list is the text `null`.
- `tools/alerting_manage_rules_types.go` defines `alertRuleDetail`; `alerts` is
  a list of alert instances.
- `tools/alerting_client.go` defines each alert with `labels`, `annotations`,
  `state`, `activeAt`, and `value`.
- Prometheus `model/labels.Labels.MarshalJSON` writes a JSON map, so
  `labels.namespace` and `labels.pod` are real paths.
- Non-string tool results are returned as JSON in a text block, with no
  `structuredContent`.

**List, then detail.** Because list summaries carry neither the
`namespace`/`pod` instance labels nor `activeAt`, the mapping does not map
Alert nodes from a list (its `$.alerts[*]` path matches nothing; only the
ToolCall is recorded). An agent lists the rules, then reads the one it needs
with `operation=get`, which maps the Alert with its labels and active-since
time.

**What the replay stub does and does not match.** The response shape (fields,
text-only envelope, `null` when empty, the 200 limit) follows v2.3.0. The
filters are a fixture approximation over the two demo rules, not full
upstream equivalence:

- Selectors (`label_selectors`, `matchers`) support a subset of Prometheus
  syntax: `name op value` pairs joined by commas, optionally inside `{}`,
  with `=`, `!=`, `=~` and `!~`. Values are double-quoted (JSON-style escapes
  such as `\"` are decoded, and a comma inside the quotes is part of the
  value) or bare (`{team=shop}`, which upstream accepts through its quote
  repair). Regexes are fully anchored but use Python `re`, not Grafana's RE2.
  Metric names, `or` and other PromQL forms are rejected.
- `label_selectors` match the rule labels in the summary; `matchers` match
  the alert instances in the detail fixtures, as Grafana does server-side.
- `search_folder` is matched against the folder UID: the fixtures carry no
  folder titles or paths, while upstream searches the folder path.
- `rule_type` is read from the detail fixture; `limit_alerts` has no effect
  (summaries carry no instances); `versions` and `datasource_uid` are
  rejected.

**Alert time decision.** The mapped `time` is `activeAt`, the "active since"
instant. The demo rule sets `for: 0s`, so the alert goes pending -> firing
immediately and `activeAt` IS the firing start (10:05). With a non-zero hold,
`activeAt` would be the pending start, not the firing start; the mapping does
not add the hold duration or relabel it as a fabricated `fired_at`.
`alertRuleDetail` is trimmed to fields relevant to mapping and provenance; the
query `data` and notification settings are omitted.

## Not confirmed

- The array `structuredContent` that real v2.1.0 list tools attach is emitted
  by the replay stubs via the `ToolResult.model_construct` probe pattern (the
  ordinary FastMCP guard requires dict-or-None). The fixture files carry the
  text block only; the structured projection is redundant for mapping.
- `detail=full_patch` (the `patch` field on commit files) is not exercised; the
  commit fixtures use `detail=stats` and `detail=none`.
- Exact pagination footer text for lists larger than one page. The fixtures are
  smaller than the default page size.
- A live homelab capture of the Kubernetes YAML formatting. Semantics are
  confirmed from source, byte formatting is not.