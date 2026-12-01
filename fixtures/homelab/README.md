# Homelab replay: a redacted capture from a real cluster

`karto demo --scenario homelab` replays 17 read calls that were captured from a real Kubernetes, Grafana and GitHub setup on 17 Nov 2026, between 22:47:23 and 22:47:36 UTC. The synthetic demo shows Karto on data that we wrote. This replay shows it on real MCP server output.

The capture is frozen. It says nothing about the current state of that cluster.

## Run it

```sh
uv run karto demo --scenario homelab --no-viewer --exit
uv run karto demo --scenario homelab
karto verify-evidence <ledger-directory>/answers.jsonl
```

The replay runs the real read-only policy, mapper and session graph against local stubs. It never opens a Connections store and makes no network calls. The stub answers only the captured calls, with their exact arguments. Any other read returns an error, never synthetic data.

All 17 reads produce **41 nodes and 46 edges** in the session graph. The empty Events read still counts in `checked.json`. The replay asks three questions and saves 7 path files:

| Question | Result |
| --- | --- |
| Is PR #2 live, and where? | Partial: PR #2 links to its merge commit, then stops at an image tag that the capture never read. No path reaches a pod. |
| What is running in mcgp-demo and which commit/PR built it? | Found: checkout pod, image tag, commit `5d72f4f`, PR #5. |
| Which Kargo freight is deployed, and which Argo CD application deploys it? | Found: Stage to current Freight, Stage to Application, Application to the checkout pod, and pod to image tag to Freight. |

A missing path doesn't prove that a deployment is absent. It shows only what these 17 reads contain.

## What the capture shows

- Checkout pod: `mcgp-demo/checkout-c5d468fff-bfz7l`.
- The running image comes from commit `5d72f4f5d56731458b37b859ba19e1bfcaa5ba95`, merged in PR #5, which repaired the AMD64 build.
- PR #2 was merged at 21:09:07 UTC on 16 Nov, as commit `1ffd6f8d2c785299abc382ed4c0cf8d59bc8b75c`. PR #3 reverted it at 21:26:03 UTC. The revert appears in titles and commit text only. The graph has no REVERTS link, because no mapping rule creates one.
- Stage `mcgp/checkout` holds Freight `mcgp/04653c5b4f93543318ca34e29f4a55efd84674bc`.
- Application `argocd/mcgp-demo` deploys to the `mcgp-demo` namespace and was **Synced** and **Healthy**. The two other pods run the MCP servers. They aren't built from the application repository.
- The CheckoutHigh5xx alert was **Normal**, not firing. Grafana still reports `activeAt` on the normal instance, and Karto doesn't treat that time as a firing start.
- The Events list was **empty**. This capture can't show a real failure event.

## How the capture was redacted

Each file holds one complete MCP `CallToolResult`, captured before the proxy changed it. Karto's own redactor ran over the text, the structured content and the metadata. A second, manual review then removed or replaced these fields in both channels:

- **Removed:** pod and host IP addresses, node names, service accounts, token and Secret references, credential environment entries, and query strings in URLs.
- **Replaced:** three internal hostnames with `host-1.example.invalid` to `host-3.example.invalid`, other email addresses with `author@example.invalid`, personal commit names with the GitHub login `alterminder`, and operator usernames with `controller`.
- **Kept:** namespaces, pod names, PR numbers, SHAs and digests, Stage and Freight names, the Application identity, `@users.noreply.github.com` addresses, and the registry name `registry.alter.lab`, which was already public.

The redactor errs on the side of removal. It drops some harmless `key` fields and masks some long paths, URLs and container IDs. `capture.json` lists every removed path for every call, without the removed values.

After the review, every file has zero private IPs, unapproved hosts, personal emails or names, node or service-account fields, URL query strings, token signatures and Secret objects. `tests/test_homelab_replay.py` checks this on every run. Automated checks can't catch every possible encoded credential or a name inside free text, so these files also had a human review.

## Files

All paths are relative to this directory.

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

## Tests

`tests/test_homelab_replay.py` checks the CLI run, the node and edge counts, every path shape and its SHA-256 digest, the exact replay of each payload, the refusal of unknown reads, and the redaction rules above.

To investigate your own live cluster instead, follow [Run Karto against your cluster](../../docs/site/run-on-your-cluster.md).
