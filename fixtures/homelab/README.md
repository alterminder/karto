# Homelab replay: redacted live capture

Captured **17 Nov 2026, 22:47:23.899793–22:47:36.067712 UTC** from the user's
live GitHub, Kubernetes and Grafana MCP upstreams. This is a frozen recovered
workload, not a synthetic incident or a claim about current state. The parent
`fixtures/` data and `eval/true_links.json` are unchanged.

## Capture and review

Connections were loaded with `sqlite3.connect`, URI `mode=ro` and `uri=True`,
from `~/.local/share/mcgp/data/karto.db`; no store initialization or migration ran.
Non-upstream settings came from `~/.local/share/mcgp/proxy.live.yaml`, pinned to
`alterminder/mcgp-demo`. An isolated `ProxyRuntime` used this checkout's mappings,
`:memory:` graph and a private temporary evidence directory, following
`docs/gitops-live-rehearsal.md`. Credentials were registered by the existing
transport builder and stayed in memory, never printed, written or committed.
Neither the active proxy nor any Connections, permissions or upstream state changed.

Only the calls recorded in `capture.json` were made in the final capture:
alert list/get, namespaced pod list/get, Events, Stage/Freight get/list,
Application get, PR get, recent commits and deployed-commit get. No pod logs,
Loki lines, Secret reads, promotions, repository writes or Grafana changes ran.
PR #5 was added because the current image was built from that AMD64 repair;
PR #2 and its revert PR #3 alone cannot explain the deployed commit.

The MCP SDK return seam was captured before FastMCP's proxy rewrote server
metadata. Each file is one complete upstream `CallToolResult` envelope, not a
reconstructed resource object. Content blocks, structured arrays/objects,
metadata and field presence are retained except for the documented removals.
The proxy's own scrubber ran on decoded JSON/YAML text, structured content and
metadata. Text with no changes stays byte-for-byte upstream text; changed text
is serialized again. A second review removed credential-reference environment
entries and base64 SVG metadata icons, and checked both content channels and
embedded payloads for token signatures and Secret objects. No Secret objects
or literal credentials were found in the final read results.

The scrubber is conservative: it removes fields containing `key`/`token` even
when harmless, and its entropy check masks some long paths, URLs, build metadata
and container IDs. These are recorded below, not silently treated as credentials.
Namespace/pod names, root PR numbers, all standalone commit/image SHA join
fields, Stage/Freight names and Application identity remain. SHA-bearing URLs
may be masked, but the corresponding SHA fields remain intact. Exact removal
locations for every envelope are in `capture.json` (`calls[].removed`).

### Reviewable capture-script description

The historical one-off Python script was inspected for this revision, not rerun
or installed as a recapture command. Its control flow was:

1. Call `install_log_scrubber()` before transport construction. Open the
   Connections database with `sqlite3.connect`, a file URI plus `mode=ro`, and
   `uri=True`; set `row_factory = sqlite3.Row`. Execute only
   `SELECT * FROM upstreams WHERE enabled=1 ORDER BY position,name`, retaining
   `github`, `grafana`, and `kubernetes`, then convert rows with `to_upstream`.
   The database closes before MCP calls; no `SettingsStore` is constructed.
2. Call `load_settings` on the live YAML and `dataclasses.replace` its upstreams,
   mappings directory, and evidence root. Construct `ProxyRuntime` with the
   existing pinned repository and a `tempfile.mkdtemp` evidence directory.
   This invokes the normal read-only guard and credential registration; no
   connection row, config file, authentication header, or environment is exported.
3. Temporarily wrap `mcp.client.session.ClientSession.call_tool` in that process.
   Await the original method; for the nine read tool names represented in the
   manifest, keep `result.model_dump(mode="json", by_alias=True,
   exclude_unset=True)` in one in-memory slot before returning the SDK result.
   This is the upstream seam, before FastMCP rewrites the proxy envelope.
4. Open `Client(runtime.proxy)`, list tool schemas, and call the manifest's reads
   sequentially with `call_tool_mcp` and a 60-second timeout. Discover the rule
   UID from the list, the checkout pod from its `app=checkout` label, the image
   SHA from that pod, and current Freight from `Stage.status.freightSummary`.
   GitHub reads use `owner=alterminder`, `repo=mcgp-demo`, PRs 2/3/5, 20 recent
   main commits, and deployed commit `detail=none` (no patches).
5. Copy each in-memory envelope, parse text as JSON or YAML, run `redact`, and
   drop Secret-kind objects recursively; apply the same treatment to structured
   content. Compare parsed before/after values to record removed field paths;
   reserialize changed text, preserving unchanged text. Write only these
   scrubbed envelopes and the schemas/call manifest. The original script did
   not implement the publication policy below; metadata, credential-reference
   env entries, and public-release privacy required subsequent offline review.
6. The original diagnostics printed call names, scrubbed summaries and error
   results, never the Connections rows. A future capture must omit payload/error
   logging and run the publication guard before any fixture write; the original
   script must not be reused unchanged. Its temporary evidence directory entry
   was removed from the manifest. `finally: runtime.close()` ends the session;
   the SDK wrapper disappears when the one-off process exits.

### Publication privacy pass

This pass operates on the already captured files only: no Connections store or
live upstream is opened. Decode every JSON/YAML text block, recurse through
structured content, metadata and embedded JSON annotations, then:

- Remove `hostIP`, `hostIPs`, `podIP`, `podIPs`, `nodeName`, `serviceAccount`,
  and `serviceAccountName` fields. No addressing, node or service-account join
  is needed by this demo.
- Replace the three unapproved internal hosts consistently with
  `host-1.example.invalid`, `host-2.example.invalid`, and
  `host-3.example.invalid`. These are ordinal placeholders, not hashes of the
  private names. Keep only the already published `registry.alter.lab` exception;
  preserve loopback and wildcard-bind addresses already in the root README.
- Keep exact `@users.noreply.github.com` addresses; replace all other commit
  addresses with `author@example.invalid`. Replace personal commit names with
  the existing GitHub login `alterminder`; keep the platform name `GitHub`.
- Replace operation usernames with `controller`; strip query strings from
  absolute and relative URLs, including avatar and probe URLs. Preserve paths,
  GitHub logins, namespaces, pod names, SHA/digests, PRs and GitOps join fields.

The per-call `removed` arrays include exact logical paths in BOTH channels,
including `.decoded` paths inside JSON-string annotations, without recording the
removed private values. Changed YAML is reformatted, not presented as a byte
copy of the original. The table below is the full 19-file inventory.

## Complete file inventory

All paths below are relative to this directory. “Scrubbed” means replaced by
`[REDACTED]`; “removed” means the field or list entry was dropped.

| File | Captured evidence | Original removals/scrubs; publication corrections |
| --- | --- | --- |
| `grafana/alerting_rules_read_list.json` | CheckoutHigh5xx UID discovery | Nothing; privacy categories all 0 |
| `grafana/alerting_rules_read_checkout.json` | Rule, query, one Normal instance, namespace/pod labels | Nothing; privacy categories all 0 |
| `kubernetes/pods_list_in_namespace.json` | All three `mcgp-demo` pods, full YAML plus compact structured rows | Token/Secret references, credential env entries and harmless `key` fields removed; container IDs/long image paths scrubbed; 12 private IP occurrences, 3 hosts, 3 nodes, 6 service-account fields and 1 probe query removed/replaced |
| `kubernetes/pods_get_checkout-c5d468fff-bfz7l.json` | Checkout detail, full SHA image and container state | Token and toleration `key` fields removed, container IDs scrubbed; 8 private IP occurrences, 2 nodes, 4 service-account fields and 2 probe queries removed in both channels |
| `kubernetes/pods_get_grafana-mcp-9966594d4-kd96w.json` | Grafana MCP pod detail | Token/Secret references, credential env entries and toleration `key` fields removed, container ID scrubbed; 8 private IP occurrences, 6 hosts, 2 nodes and 4 service-account fields removed/replaced in both channels |
| `kubernetes/pods_get_kubernetes-mcp-655977cf69-sltkw.json` | Kubernetes MCP pod detail | Token/Secret references, credential env entries and harmless `key` fields removed, container IDs/long image paths scrubbed; 8 private IP occurrences, 2 nodes and 4 service-account fields removed in both channels |
| `kubernetes/events_list.json` | Actual empty Events result (`# No events found`) | Nothing; no Event invented; privacy categories all 0 |
| `kubernetes/resources_get_stage.json` | Stage `mcgp/checkout`, current freightSummary and health | Harmless update `key` removed, long paths/URLs/commit-message paths scrubbed; 2 controller usernames replaced in both channels |
| `kubernetes/resources_list_stages.json` | Stage list (one Stage), agreeing current freightSummary | Same Stage removals as get; 2 controller usernames replaced in both channels |
| `kubernetes/resources_get_freight.json` | Current Freight, image tag/digest and verification | Nothing; approved registry identity retained; privacy categories all 0 |
| `kubernetes/resources_list_freights.json` | Three real Freight records, current and older images | Nothing; approved registry identity retained; privacy categories all 0 |
| `kubernetes/resources_get_application.json` | `argocd/mcgp-demo`, authorized Stage, destination namespace, Synced / Healthy | 6 internal-host occurrences (including embedded annotations) and 6 controller usernames replaced in both channels; sync revision retained as context, not joined into GitHub |
| `github/pull_request_read_2.json` | Merged incident PR #2 | Long URL/body paths scrubbed, metadata icons removed and build suffix scrubbed; 2 avatar queries removed in both channels |
| `github/pull_request_read_3.json` | Merged revert PR #3 | Long URL/body/branch text scrubbed (Revert and #2 remain), metadata icons removed and build suffix scrubbed; 2 avatar queries and 2 relative URL queries removed in both channels |
| `github/pull_request_read_5.json` | Merged AMD64 build-repair PR #5 | Long PR URL scrubbed, metadata icons removed and build suffix scrubbed; 2 avatar queries removed in both channels |
| `github/list_commits.json` | 11 main commits, including incident/revert and current build | Long URLs and some revert-body/branch text scrubbed, metadata icons removed and build suffix scrubbed; 10 disallowed email occurrences and 34 human names replaced, 44 avatar queries removed in both channels; 34 approved noreply addresses retained |
| `github/get_commit_deployed.json` | Current deployed commit, `detail=none` (no files or patch requested) | Long URL scrubbed, metadata icons removed and build suffix scrubbed; 2 disallowed email occurrences and 2 human names replaced, 4 avatar queries removed in both channels; 2 approved noreply addresses retained |
| `capture.json` | Capture window, per-call times/arguments, original read input schemas, identities and exact removal locations | Temporary evidence path omitted; 192 additional exact logical privacy-removal locations recorded without copying private values; privacy categories all 0 |
| `README.md` | This inventory and capture/replay method | No auth values, private originals, raw envelopes or temporary machine paths; privacy categories all 0 |

Counts include repeats in both text and structured channels. In all 19 files the
post-review counts are **0** for private IPs, unapproved internal hosts, original
disallowed emails, personal names beyond logins, node identities, service-account
fields, query URLs, token signatures and Secret kinds. Controller usernames are
now placeholders only. Across the envelopes, removed/replaced occurrences were
36 private IPs, 15 internal hosts, 12 disallowed emails, 36 human names, 9 nodes,
18 service-account fields, 57 absolute URL queries, 2 additional relative URL
queries, and 10 controller usernames. The 36 approved noreply addresses remain;
12 email placeholders are not real addresses. No credential values were loaded
for this offline revision; the original capture's known-credential check is not
claimed as a newly repeated check.

## Observations, not a new failure

- Checkout pod: `mcgp-demo/checkout-c5d468fff-bfz7l`.
- Current image commit: `5d72f4f5d56731458b37b859ba19e1bfcaa5ba95`, merged PR #5.
- Incident PR #2 merge: `1ffd6f8d2c785299abc382ed4c0cf8d59bc8b75c`,
  16 Nov 21:09:07 UTC. Revert PR #3 merged at 21:26:03 UTC. Its title and
  revert commit text record the revert; the graph does not invent a REVERTS edge.
- Stage: `mcgp/checkout`; current Freight:
  `mcgp/04653c5b4f93543318ca34e29f4a55efd84674bc`.
- Application: `argocd/mcgp-demo`, destination namespace `mcgp-demo`,
  **Synced / Healthy**. The two other pods are MCP infrastructure, not builds
  from the application repository.
- CheckoutHigh5xx: **Normal**, not firing. Upstream still reports `activeAt` on
  the Normal instance; that timestamp is not relabelled as a firing start.
- Events: **empty**. This capture cannot demonstrate a real nonempty failure Event.

## Replay and verification

```sh
uv run karto demo --scenario homelab --no-viewer --exit
uv run karto demo --scenario homelab
karto verify-evidence <printed-ledger-directory>/answers.jsonl
```

The scenario drives the real write guard, mapper and graph against local stubs.
All 17 captured reads run, producing **42 nodes / 49 edges** (26 domain records,
16 graph ToolCalls; the empty Events read is still counted in `checked.json`).
Seven graph questions retain one partial path (PR #2 to its merge commit,
stopping at an image tag that is not fetched) and six found, digest-verifiable
paths, seven exported path files in all:
PR #2 → Commit; checkout Pod → ImageTag → Commit → PR #5; Stage → current
Freight; Stage → Application; Application → checkout Pod; Pod → ImageTag →
current Freight. No path from PR #2 to a captured Pod is found. Missing evidence
is not proof that a deployment is absent outside the captured resources.

The shared fixture stub accepts `--fixture-dir fixtures/homelab`, or the existing
`KARTO_FIXTURES_DIR` override when passed into the subprocess environment. A
capture manifest selects exact-argument replay; unknown repositories, PRs,
selectors and uncaptured reads return an error rather than synthetic data.
`karto demo` without `--scenario homelab` is unchanged. Both sets are included in
the wheel. The normal viewer and evidence/handoff checks work for either.

`tests/test_homelab_replay.py` checks the headless CLI, counts, all path shapes and
SHA-256 digests, exact captured payload replay, unknown-read refusal, and fixture
publication safety. The scanner rejects provider token signatures, auth values,
private keys, high-entropy non-identity strings, embedded Secret kinds, RFC1918
IPv4 ranges, unapproved internal hosts, non-noreply emails, personal commit names,
node/service-account fields, non-placeholder controller usernames and URL queries.
The only hostname exception is the already published registry; the only email
placeholder exception is `author@example.invalid`. SHA/digest, UUID and reviewed
protocol/fixture names remain identity exceptions. Negative controls cover both
payload channels, range boundaries, exact-domain allowlists and embedded values.
The original capture also had an in-memory exact registered-credential review;
this offline revision does not reopen credentials. These checks cannot recognize
every possible unknown encoded credential or an arbitrary person's name in
free-form prose; the complete inventory also requires human review.

For fresh live state, follow the root README's **Connections page** walkthrough.
Configure/Test the user's live upstreams, Apply only when a settings change is
intended, then connect an agent to `karto serve` and re-read the resources. This
replay never reads the live Connections store or makes network tool calls.
