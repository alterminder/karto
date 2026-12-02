# Concept, value and roadmap

Core proxy capabilities are built; [Decisions](decisions.md) records the key architectural choices, and [How it works](../site/how-it-works.md) ([diagram](../site/how-it-works.svg)) gives a plain-language overview.

## Value

**The problem.** During an incident an agent reads from four or five MCP servers: Grafana for the alert, Kubernetes for the pod, the registry for the image, GitHub for the commit and pull request, Argo CD for what synced. Each server returns its own records, and none of them say how they connect. The agent links them in its head: this pod runs that tag, that tag is this commit. Those links are guesses. They cost tokens on every hop, and once the chat ends nothing is left that someone else can check.

**What the proxy adds.** It sits between the agent and those servers and passes results through unchanged, except log reads (`pods_log`, `query_loki_logs` and `query_loki_patterns`), which arrive line-bounded and redacted. While it does, it maps them into records and joins them on exact keys under reviewed rules, for example image tag = full commit SHA or Application sync revision = config commit. When the agent asks how an alert relates to a pull request, `graph_path` returns the chain. Every link names the calls that produced it, and the answer comes with a diagram. If a record is missing, the proxy names the read that would fill the gap instead of letting the agent guess past it. The answer path is saved with SHA-256 digests, so it can be checked later, after the live data has changed.

**Who it is for.** SRE and platform teams who already run an agent (Claude, Codex, their own) against their own MCP servers. The proxy replaces none of them; it adds one MCP connection in front of them. Mappings are YAML files. The shipped ones cover GitHub, Kubernetes with Argo CD and Kargo, Grafana, Hubble and an OCI registry. A team adds its own servers with `draft_mapping`, and a person approves each new mapping.

**What changes for the team:**

- Links in an answer can be traced to source calls instead of being taken on trust.
- Gaps are visible: a partial path shows exactly which record is missing.
- A fix starts from a frozen, verified scope (`fix_scope`, `handoff_bundle`). The proxy itself stays read-only.
- Past incidents keep their answer paths. Later sessions get the route shape as a hint (`past_routes`) and the old paths as dated evidence (`evidence_query`).

**The lifecycle, decided by the proxy.** A graph database stores whatever it is given; the hard part of agent memory is deciding what is written, trusted, merged and forgotten. For incident evidence the proxy decides:

| Question | Answer |
| --- | --- |
| What gets written | Only results of reviewed read tools, through reviewed mappings |
| What gets trusted | Edges that cite their source calls; answer paths verified by SHA-256 before reuse |
| What gets merged | Exact-key joins under reviewed rules; no fuzzy matching, no LLM extraction |
| What gets forgotten | The working graph, at session end; verified answer paths stay as dated observations |

**What it does not do.** A path shows that records are linked and in what time order, not that one caused the other. The proxy does not fix anything and does not decide for the agent: the agent can still ignore the path or misread it. Links are only as good as the mapping rules and the source data. An OCI revision label, for example, is the builder's claim.

**What has been measured.** Four evaluation rounds on frozen synthetic replay data ([evaluation](../research/evaluation-log.md)): Round 1 with Sonnet scored 30/30 with the proxy against 29/30 without it; Round 2, on a larger world, scored 30/30 against 23/30 with Sonnet and 16/20 in both arms with Haiku. In Round 3 (Gemini, small world), every valid run in all arms was correct. Round 3b (Qwen4, large world) scored 26/30 with the proxy against 22/30 without it. Proxy runs used more time and tokens or credits per run. Rounds 3 and 3b showed no clear benefit from route hints. No round measured the current build or whether a cheaper model can match a stronger one with the proxy, so those claims are not made.

## How the graph is built

No model builds the runtime graph. Reviewed YAML maps allowed MCP read results into records and exact-key joins. Every hop cites its source calls; unmapped results add no domain records. The agent receives allowed results unchanged and spends no tokens writing the graph. The exception is log reads (`pods_log`, `query_loki_logs`, `query_loki_patterns`), which arrive line-bounded and redacted.

## Why the proxy builds it and not the agent

| Property | What it gives |
| --- | --- |
| Deterministic links | A reviewed rule matches exactly or not at all; correctness still depends on the rule and source data. |
| Cited calls | Each edge names the calls that produced it. |
| Missing evidence | A hint names what has not been fetched; a partial path shows the reachable chain. |
| Durable result | Answer paths are saved with SHA-256 digests for later verification. |
| Model-independent capture | Every model gets the same mapping rules, but need not use the evidence equally well. |

The agent still reads full raw results, except log reads (`pods_log`, `query_loki_logs`, `query_loki_patterns`), which return bounded, redacted text. Only mapped records join, and a path shows linkage, not cause. In the [evaluation rounds](../research/evaluation-log.md), Round 1 Sonnet scored 30/30 proxy versus 29/30 direct, and Round 2's large world scored 30/30 versus 23/30 with Sonnet and 16/20 in both Haiku arms. Proxy runs were slower and more token-heavy overall. Declared-pair scoring includes identifier-format penalties and does not grade all prose. These are historical measurements, not a current-build evaluation or proof of cheaper-model equivalence.

## Will the agent use the proxy's graph instead of its own reasoning?

Initialize instructions steer the agent to fetch narrowly, call `graph_path`, follow useful hints and include the returned diagram. Real-agent acceptance checks graph use, the answer and its ledger; scripted replays alone do not establish chat behavior. The agent can still ignore evidence or name the wrong endpoint. An opt-in compact-response mode remains only an idea. Unchanged upstream results are the current contract. The exception is log reads (`pods_log`, `query_loki_logs`, `query_loki_patterns`), which arrive line-bounded and redacted (see [read-only policy](../site/read-only-policy.md)).

## Mappings: a shared library plus per-site settings

Five server mappings ship: GitHub, Kubernetes (including Argo CD/Kargo), Grafana, Hubble and OCI registry. Output versions, YAML list mode, alert labels and image-tag conventions still matter. Registry manifest digests and OCI revision labels provide an alternative to tag-equals-SHA lineage, but labels remain builder claims.

Connections supports reviewed reads and `draft_mapping`: the user's own agent proposes YAML from redacted session samples; the proxy validates it and shows a diff and dry run. A person approves and applies it. Declared record types and custom join edge types are built. There is no runtime model extraction or automatic join approval.

The graph, its cited calls, the ledger and the query tools do not depend on the incident domain; only the built-in record types and the fixing tools do. A domain fits when several MCP servers share exact identifiers and a wrong link is costly: release traceability (issue key → PR → commit → deploy) and vulnerability triage (CVE → image digest → running Pod → PR) reuse most of the shipped mappings. A domain fits poorly when its links are only semantic (documents, chat): the proxy refuses to invent those links, so it has little to add there.

## What is kept after an incident

The working graph is discarded. Answer paths, hints, refusals, checked counts and session/scope metadata remain in per-run ledger directories; raw tool results do not. The Incidents tab opens saved paths only after digest verification. `evidence_query` indexes verified paths across runs without merging graphs or presenting old observations as current state. A per-session `evidence.rl` (merged from that session's path files at session close, one writer) and whole-graph snapshot retention remain deferred; see [retention reasoning](what-is-kept-decision.md).

## Learning routes from past incidents

`past_routes` and `graph_path` hints use saved route shapes: start type and alert name, type sequence, producing tools, join rules and hints, not pod names or SHAs. Frequencies and alternative routes are suggestions, never answers; current state must be re-read. The evaluation runner has a `proxy-routes` arm; Rounds 3 and 3b ran it without a clear route-hint benefit (see the deferred [route traffic overlay](#route-traffic-overlay-deferred)).

## After the graph: fixing

| Step | Access | Status |
| --- | --- | --- |
| Read past incidents | `evidence_query`, Incidents and Relate's read-only path server | Built |
| Scoped reads | `fix_scope` restricts reads to the verified app path and reviewed dependencies | Built; config-repository records are context-only |
| Handoff | `handoff_bundle` packages a brief, verified path, read-only config and manifest | Built; target commands are copied, not executed |
| GitHub writes | A separate fixing agent opens a PR through `/scoped/github`; a person reviews it | Built: agentgateway exchanges the scope JWT at `contrib/fixer-issuer` for a single-repo GitHub App token; `scope-check` enforces branch, approved plain-file paths, cumulative cap, live diff and one PR per scope |
| Gateway-enforced scope | `issue-token` signs a verified bundle; `scope-check` checks call arguments (single-use `jti` for pod restart; durable one-PR state and file-mode guard for GitHub) | Built and tested end to end with agentgateway v1.7.0 on `/scoped/mcp` (pod restart) and `/scoped/github` (GitHub PR) ([details](graph-scoped-gateway-access.md), [credential brokering](credential-brokering.md)) |

Any fixing agent can take the bundle. The proxy grants no write authority. GitHub writes go through an external GitHub App token issuer (`contrib/fixer-issuer`) behind agentgateway.

## Production failures beyond a bad commit

| Evidence | Built coverage | Live limit |
| --- | --- | --- |
| OOMKilled, CrashLoopBackOff, ImagePullBackOff | Pod first-container status and Pod-linked Events | Synthetic replay Events differ from captured `homelab` scenario (which has empty Events). |
| Network policy drops and DNS | Hubble Flow summaries and Cilium/Kubernetes Policy joins | User-run Hubble upstream; only reported denial names join. |
| Memory and CPU | Dated Prometheus and `pods_top` observations linked to Pod | `pods_top` has no source timestamp; requires cluster metrics RBAC. |
| Certificate expiry, degraded storage | Certificate references; Longhorn Volume -> PVC -> Pod | Requires read-only Kubernetes RBAC for Certificate/Volume kinds. |
| Config changes | Application -> repository-qualified Commit -> PullRequest | Built for configured `config` repositories; linkage is not cause and never authorizes config fixes. |

Unsupported/not-included mappings in the current release: Velero, Argo Rollouts, and Kyverno.

## Evaluation summary

Round 1 completed 60 Sonnet runs; Round 2 added 130 runs across large Sonnet/Haiku worlds and the lean small-world proxy. Round 3 ran 70 of 90 planned Gemini runs before a quota limit, and Round 3b ran 90 Qwen4 runs. Questions, truth sets, scorer, and result tables are preserved; raw transcripts were omitted to avoid committing raw fixture secret-shaped strings. The [evaluation report](../research/evaluation-log.md) records limits, misses, and repairs.

## Roadmap

Core proxy capture, YAML mappings, replay scenarios (`synthetic` and `homelab`), static HTML export (`karto export-static`), `agentgateway` split-route scope enforcement (`/scoped/mcp`, `/scoped/github`, `/github-read/mcp`), mTLS certificate-bound scope JWTs (`cnf.x5t#S256`), SQLite secret encryption, per-run time/token breakdown, `karto audit`, `karto check-mappings`, bounded redaction of `pods_log`, `query_loki_logs` and `query_loki_patterns`, full-text search over past incidents (Relate BM25, `evidence_query(text=...)`) and read-only `action_check` are implemented.

### What's next

- Add Kargo promotion as a scoped executable action (read-only post-action health check `action_check` is already implemented).
- Gateway SVID `actor_token` support once `agentgateway` exposes gateway workload identity in `oauthTokenExchange.actorToken.source` ([credential brokering](credential-brokering.md)).
- Run an updated evaluation against the current build and mappings.
- Keep `graph_query` from blocking the proxy on large graphs. It copies the whole session graph on the event loop before its deadline starts, and join edges do not count toward `node_cap`, so 20 Applications and 400 pods in one namespace (500 nodes, 5,517 edges) took 3.35 s to copy and every query timed out at 2 s. Options: count join edges toward the cap, start the deadline before the copy, or copy only the subgraph the query can reach.

Shared evidence storage, whole-graph retention, and executable fixes inside the proxy remain out of scope.

### Route traffic overlay (deferred)

A Connections/Incidents viewer layer that draws saved `past_routes` shapes across incidents with per-link run counts: the current path heavy, other routes faded. **Status: deferred; needs further evals first.** `past_routes` reuse has not shown a clear benefit yet. Round 3b (Qwen4, large world, three repetitions per question per arm): proxy-routes 27/30 correct vs proxy 26/30, median 91 s vs 93 s, median credits per run 0.786 vs 0.698, total credits 37.88 vs 48.33. Round 3 (Gemini, small world, matched cells): proxy-routes 98.0 s vs proxy 94.4 s, tokens 1.23x vs 1.21x direct ([evaluation](../research/evaluation-log.md), [Round 3 overview](../research/eval-round3-overview.md)). What would unblock it: a larger or repeated proxy vs proxy-routes comparison, with more repetitions per question and isolated timing, that shows routes reduce time, cost or errors.

### Later options

- **Gateway SVID exchange:** automatic gateway workload SVID sourcing in `actorToken` (`privateKeyJwt` authenticates the gateway meanwhile; [credential brokering](credential-brokering.md)).
- **Pair with CNCF Cartography (idea; not built):** read [Cartography](https://github.com/cartography-cncf/cartography)'s inventory graph (Neo4j-backed) through a proxied MCP call and join on Kubernetes Pod/Namespace/ServiceAccount and GitHub repo. Cartography tracks what exists as of its last sync; Karto tracks what the agent observed during an incident.
- **Similar past incidents by meaning (idea; not built):** add vector embeddings next to the BM25 index in `evidence_query`, so "checkout keeps crashing" also finds a past "payments pod OOMKilled restart loop" with no shared words. Relate 1.4.0 makes `db.create.setNodeVectorProperty` and vector `SEARCH` fast; embeddings only rank past runs and never create graph links.
- **Additional domains:** Linear or Jira mappings plus an issue-key join to GitHub (`ABC-123` -> PR -> Commit -> Deploy -> Pod).
