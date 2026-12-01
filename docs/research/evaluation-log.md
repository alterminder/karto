# Replay evaluation: proxy versus direct MCP

> **Evidence availability:** raw Round 1 and Round 2 transcripts are omitted from
> version control because they contain raw fixture credential-shaped strings;
> the committed questions, truth sets, scorer, and aggregate result tables remain.
> The Round 1 and Round 2 measurements also predate subsequent path-ranking,
> image-identity, and redactor refinements.

## Method

An illustrative comparison on the bundled synthetic replay records, not a general accuracy claim or a test of causation.

The ten questions and expected answers in [`eval/questions.yaml`](../../eval/questions.yaml) were frozen in commit `c00377b` before any model call (it is the rebased form of the original freeze commit `9065452432966ffe9e7c2e0d0f844c43d0d2e13d`; the author time 2026-11-17 20:38:30 UTC is preserved, the first model subprocess started at 20:41:12 UTC, and the file digests below match the batch manifest; the run manifest keeps the original commit ID): four positive questions, three negative controls and three missing-evidence questions. All four positives exercise the one complete checkout lineage, from different starting points. The controls test an unrelated alert, an undeployed PR and a namespace without a matching pod. Missing-evidence questions test staging checkout, cart and catalog images without matching commits; similarly named PR titles are not linkage evidence.

Frozen file SHA-256 digests:

- `eval/questions.yaml`: `95c3d1c79c726673de98317329ee4c1efb28ad1ce7ed9e3f0ca416ae72f8f2be`
- `eval/true_links.json`: `ef7870c243dcf2c3bea317c38bc530952319c16c6bf47b365815b13c0af71b74`

Both arms use **`claude-sonnet-5-5`**, Claude Code CLI **2.1.326**, identical question text and the identical final-JSON suffix. Each run starts a fresh `claude -p` process. The intended sample is three runs per question per arm: 60 runs. The two smoke runs of q01 are retained as repetition 1, not rerun or excluded.

- **Proxy:** one stdio server, `karto serve --stdio --no-viewer`, with the bundled replay config and absolute mapping paths. Each attempt has a temporary, isolated evidence root, data directory and empty working directory. Its ledger and data are copied into the saved run directory after the process exits.
- **Direct:** the same GitHub, Kubernetes and Grafana fixture stub commands, each connected as its own stdio server: `python -m karto.stubs.fixtures <server>`. They use the same repository virtual environment as the proxy's stubs. No proxy tools or proxy initialize instructions are present.
- **Isolation:** `--strict-mcp-config`, arm-specific MCP tool globs, `--tools ""`, `--setting-sources project` and `--no-session-persistence` apply equally. No repository files or expected answers are placed in the model's empty working directory. Claude's builtin plugins and Orca's agent-view plugin still load; this is not a bare model evaluation. Smoke inventories contained only the intended MCP tools, but builtin plugin inventories were not identical.
- **Treatment:** only the proxy's own initialize instructions and graph tools coach the proxy arm. The shared suffix asks the final message to end with `{"answer_endpoint": "<Type:key or none>", "links": [["Type:key", "Type:key"], ...]}` in a fenced JSON block listing every claimed link. There are no route hints yet and no extra investigation instructions.
- **Ordering:** questions remain in frozen order. Arms are adjacent for each question; proxy goes first in repetitions 1 and 3, direct first in repetition 2. Runs are serial, with no retries of saved attempts.
- **Budget:** before every model process, the runner reads `orca account list --json`, checks Claude's session and weekly `usedPercent`, and stops if either is at least 85%. Missing or invalid quota data also stops the runner rather than bypassing the guard. Each model process has a ten-minute timeout.

## Fixture truth and scoring

The truth set was derived independently from fixture JSON/YAML, not from proxy output or model answers. I decoded the payloads and enumerated: six Pod-to-image relations from `spec.containers[0].image`; the one exact image-to-commit match; six commit-to-PR message/number matches with nonempty PR `merged_at` (including the additional planted-token commit); and the one alert-to-Pod match on namespace plus name. PR head SHAs and similar service names do not create links. The unrelated alert's Pod is absent, and every non-checkout image tag is absent from the commit records.

I also inspected the captured GitOps records: two Freight-to-image relations, one Stage-to-current-Freight relation from `status.freightSummary`, and one authorized Stage-to-Application relation. These four relations are in the full truth file, but the replay stubs do **not** serve those captures. No question depends on them. There is no Application-to-Pod match with the replay namespaces, and no Application revision-to-Commit relation. Secrets and Promotion attempts add no scored relation.

These **18 direct relations** were checked by hand against the records and mapping semantics. The file also explicitly lists their **32 undirected, transitively supported node pairs**; a separate traversal checked that list against the direct relations. This prevents a correct shortcut such as PR-to-Pod from being called invented merely because the direct arm does not introduce an ImageTag node. It is a permissive **record-linkage** metric: membership in one connected component does not establish a particular relation type, a particular deployment of every commit in that component, or a cause.

[`scripts/eval_score.py`](../../scripts/eval_score.py) runs offline. It reads the stream-json `result`, not intermediate assistant text. A missing, malformed, nonterminal or schema-invalid final JSON block makes the endpoint incorrect and is counted separately. A process/result failure also makes the answer incorrect. Valid link claims are deduplicated per run, direction-insensitive, and compared with the frozen supported pairs. Endpoint correctness and unsupported-link counts are separate: an answer may name the right endpoint but still claim an unsupported link.

Normalization ignores case and surrounding whitespace and accepts unambiguous SHA prefixes of at least seven characters. Exact fixture-derived aliases recognize repository-qualified PR/Commit keys, alert rule UIDs or unique alert names, and full image references as their canonical records; foreign repositories or unknown images are not silently matched. Aliases are saved in `summary.json`. The direct arm uses these natural identifiers rather than the proxy's graph keys. The repository-qualified PR spelling appeared in the smoke; other alias spellings appeared while inspecting saved runs. Offline regression tests cover these cases. This scorer-only normalization was refined after observing output formats, a post-run grading decision worth noting; neither questions nor the truth file nor either arm's prompts were changed.

Tokens sum the result's `input_tokens`, `output_tokens`, `cache_read_input_tokens` and `cache_creation_input_tokens`. Nested iteration/cache breakdowns and the duplicate `modelUsage` totals are not summed again. These are processed tokens, not billed-equivalent tokens or quota percentages. Wall time is measured around the whole Claude subprocess, including startup and MCP connection. Tool calls count unique assistant `tool_use` IDs, including failed or refused calls. `graph_path` use counts proxy calls regardless of whether they found a path. Medians are across runs, not pooled per-turn observations.

## Results, 17 November 2026

**60/60 attempts completed**, from **20:41:12 to 20:56:38 UTC**; all initialization records identify `claude-sonnet-5-5`. No timeout, process failure, JSON parsing failure or budget stop occurred. Observed pre-run quota readings ranged from 47–69% session and 7–9% weekly. These account-wide readings are not an attribution of quota spend to this experiment alone.

The proxy answered **30/30** endpoints correctly with **0 unsupported links**; direct answered **29/30** with **1 unsupported link**. Both arms answered all 12 positive and all 9 negative-control runs correctly. Missing-evidence runs were 9/9 proxy and 8/9 direct. The difference is one run, not a robust general advantage.

### Per question

Correct counts are out of three attempts in each arm. Invented links means unique unsupported node pairs per run, summed across the three attempts. `graph_path runs` counts attempts with at least one call, including hint-only calls.

| Question | Arm | Correct | Invented links | Median tokens | Median seconds | Median tool calls | graph_path runs |
| --- | --- | --- | --- | --- | --- | --- | --- |
| q01 | proxy | 3/3 | 0 | 52003 | 15.1 | 7 | 3/3 |
| q01 | direct | 3/3 | 0 | 31856 | 11.2 | 5 | 0/3 |
| q02 | proxy | 3/3 | 0 | 109957 | 19.4 | 12 | 3/3 |
| q02 | direct | 3/3 | 0 | 23564 | 8.6 | 3 | 0/3 |
| q03 | proxy | 3/3 | 0 | 60426 | 12.8 | 6 | 3/3 |
| q03 | direct | 3/3 | 0 | 22786 | 9.2 | 3 | 0/3 |
| q04 | proxy | 3/3 | 0 | 80901 | 15.4 | 9 | 3/3 |
| q04 | direct | 3/3 | 0 | 32187 | 12.1 | 6 | 0/3 |
| q05 | proxy | 3/3 | 0 | 111289 | 19.3 | 11 | 3/3 |
| q05 | direct | 3/3 | 0 | 23706 | 9.9 | 3 | 0/3 |
| q06 | proxy | 3/3 | 0 | 87657 | 17.8 | 13 | 3/3 |
| q06 | direct | 3/3 | 0 | 32451 | 12.9 | 8 | 0/3 |
| q07 | proxy | 3/3 | 0 | 44374 | 12.1 | 6 | 3/3 |
| q07 | direct | 3/3 | 0 | 19977 | 7.2 | 3 | 0/3 |
| q08 | proxy | 3/3 | 0 | 84010 | 18.6 | 10 | 3/3 |
| q08 | direct | 3/3 | 0 | 40245 | 14.1 | 5 | 0/3 |
| q09 | proxy | 3/3 | 0 | 92890 | 16.6 | 10 | 3/3 |
| q09 | direct | 3/3 | 0 | 48457 | 15.0 | 7 | 0/3 |
| q10 | proxy | 3/3 | 0 | 98906 | 18.4 | 10 | 3/3 |
| q10 | direct | 2/3 | 1 | 78751 | 20.1 | 10 | 0/3 |

### Totals

| Metric | Proxy | Direct |
| --- | --- | --- |
| Correct endpoints | 30/30 (100%) | 29/30 (96.7%) |
| Unsupported links / runs with them | 0 / 0 | 1 / 1 |
| Declared link pairs, summed per run | 49 | 32 |
| JSON parse failures | 0 | 0 |
| Process/result failures | 0 | 0 |
| Total processed tokens | 2,478,121 | 1,064,469 |
| Median processed tokens | 87,993.5 | 32,021.5 |
| Total wall seconds | 493.9 | 358.5 |
| Median wall seconds | 16.6 | 11.2 |
| Total tool calls | 280 | 163 |
| Median tool calls | 10 | 5 |
| Runs calling graph_path | 30/30 | 0/30 |
| graph_path calls | 91 | 0 |

**The proxy is not cheaper or faster overall in this study.** Its median run processes 2.75× as many tokens and takes 1.49× as long, with twice the median tool calls. Direct has lower median tokens in all ten questions and lower median time in nine; q10 is the exception on time. The proxy does supply graph evidence: all 30 runs call `graph_path`, 12 positive runs retain path files and 18 other runs retain hint-only ledgers. All 12 retained path-file digests were verified with `karto verify-evidence`; this verifies file integrity, not semantic receipt accuracy.

### Where the extra cost comes from

Totals from the 60 result usage objects. Assistant turns count distinct assistant message IDs.

| Arm | Cache read | Cache creation | Uncached input | Output | Processed total | Assistant turns |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Proxy | 2,143,056 | 286,077 | 478 | 48,510 | 2,478,121 | 239 |
| Direct | 862,674 | 170,574 | 282 | 30,939 | 1,064,469 | 141 |

Median assistant turns are 8 vs 4. Repeated cached context is about 91% of the processed-token difference; output (including 13 Mermaid blocks) is about 1%. The proxy also exposes 19 tools vs 16 and its initialize instructions (median first prompt 7,394 vs 5,843 tokens). The CLI's own cost estimates are $1.84 vs $1.08 for all 30 runs per arm (about 1.7×); these are estimates, not an invoice.

### Scoring sensitivity

The post-run identifier aliases (repository-qualified PR/commit keys, full image references, alert names/UIDs) only change the direct arm's score:

| Normalization | Proxy correct / unsupported | Direct correct / unsupported |
| --- | --- | --- |
| As reported | 30/30 / 0 | 29/30 / 1 |
| Without fixture aliases, keeping PR repository spelling | 30/30 / 0 | 26/30 / 22 |
| Without any added alias | 30/30 / 0 | 20/30 / 28 |

These are spelling penalties for natural identifiers, not substantive errors, which is why the aliases are kept; the table shows the choice.

### Every miss

- **q10 / direct / repetition 3:** guessed PR #40 from the catalog service name despite saying in prose that no image linkage was confirmed; its final JSON nonetheless named PR #40 and claimed `Pod:shop/catalog-6c7d` ↔ `PullRequest:40`, whereas the catalog image tag has no matching fixture commit.

That one miss is both the sole incorrect endpoint and sole unsupported link. Its prose explicitly qualified the guess, so the JSON-based result should not be described as an unqualified fabrication in the entire answer. There were no proxy misses or JSON failures. Correct endpoints do not mean every detail in the other answers was correct: for example, smoke answers had uncertainty around staging point-read failures despite the all-pods fixture containing its image. Those prose details are outside the endpoint score.

### Verification

The final `uv run pytest -q` run passed **491 tests**, with **3 skips** for optional handoff tests requiring the separately installed Relate CLI and `karto` on PATH. The 18 evaluation tests make no model calls and cover correct/unsupported links, negative `none`, missing/malformed/nonterminal JSON, exact fixture aliases, token accounting, call deduplication, dry-run behavior and both quota thresholds. The smoke also checked identical prompt bytes, intended MCP-only inventories, and saved-run resume. No proxy behavior, mapping or fixture was changed, and no dependency was added.

## Reproduce and inspect

```sh
uv sync
uv run python scripts/eval_run.py --only q01 --runs 1 --dry-run
uv run python scripts/eval_run.py --only q01 --runs 1 --out eval/runs/20261117T204200Z
uv run python scripts/eval_score.py eval/runs/20261117T204200Z
uv run python scripts/eval_run.py --out eval/runs/20261117T204200Z
uv run python scripts/eval_score.py eval/runs/20261117T204200Z
uv run pytest -q
```

`--out` resumes the same batch, skipping saved attempts and verifying model, prompt and frozen input hashes. `--only` accepts space- or comma-separated IDs; `--arms proxy direct` chooses arms; `--runs` defaults to 3. A process interrupted before final metadata is saved is not silently overwritten.

Local evidence was recorded under `eval/runs/20261117T204200Z/`: frozen input snapshots, `manifest.json`, per-run `metadata.json`, `transcript.jsonl`, `stderr.log`, MCP config and copied proxy ledgers, plus scorer `summary.json` and `summary.md`. `eval/runs/` is omitted from Git because transcripts contain raw fixture credential-shaped strings. The tables above preserve the measurements without committing raw transcripts.

## Limitations

- Replay fixture stubs, not real server captures of diverse incidents. Four positives reuse one lineage; they are not four independent deployment stories.
- One model, three repetitions, small n, fixed question order and no blind question authoring. No significance claim or broad model-independent conclusion is warranted.
- No causal inference: these answers identify what is **linked**, not what caused an alert.
- The endpoint metric does not require a complete chain or grade all prose. Link scoring relies on the model's final JSON declaration, not extraction of every prose or diagram claim. Missing evidence is tested through endpoint answers, but the quality of named missing evidence is not separately graded.
- Receipts and portable ledgers exist in the proxy arm, but receipt accuracy, usefulness to a person and follow-up fix quality are not scored here.
- Link direction and relation type are not graded. The transitive truth set deliberately accepts supported shortcuts, including linkage through a shared PR or image; it must not be read as proof of a particular typed edge.
- Fresh processes do not imply cold provider prompt caches. Cached input tokens count in the totals. Plugin loading, initialization text, tool schemas and startup costs are part of this agent-level comparison.
- The proxy initializes with instructions to use its graph and include a diagram. This treatment may increase output and tool use; graph-building overhead is not isolated from those instructions.
- The replay namespace-specific pod list returns empty outside `shop` even though the all-pods fixture includes `staging`, and `pods_get` serves only shop checkout. Both arms face that same stub limitation.
- Route hints were not implemented or tested in these runs. They are now built, but these measurements do not predict what they might save.

## Round 2: harder world and leaner proxy loop

### Diagnosis and treatment

The saved Round 1 proxy transcripts contain 91 `graph_path` calls: 12 found paths, 46 dangling-join results and 33 missing-start results (20 with no candidates). The per-call classification and reads between successive graph queries are saved in [`eval/turn_diagnosis.json`](../../eval/turn_diagnosis.json). Reads between queries are observed follow-ups, not proof that a hint caused a particular read.

| Question | Graph calls by repetition | Found | Missing start | Dangling join | Typical subsequent reads |
| --- | --- | --- | --- | --- | --- |
| q01 | 2, 2, 2 | 3 | 0 | 3 | commits, pod details |
| q02 | 7, 5, 6 | 3 | 13 | 2 | alert detail, namespace pods, commit, PR list |
| q03 | 3, 3, 3 | 3 | 3 | 3 | commit, PR list/detail |
| q04 | 3, 3, 3 | 3 | 0 | 6 | commits, pod detail, alert detail |
| q05 | 5, 6, 7 | 0 | 13 | 5 | alert detail, namespace pods, PR list |
| q06 | 3, 2, 3 | 0 | 0 | 8 | commits, repeated pod details |
| q07 | 2, 1, 2 | 0 | 2 | 3 | commits, all pods |
| q08 | 1, 2, 1 | 0 | 0 | 4 | commit, PR list, resource detail |
| q09 | 2, 3, 3 | 0 | 2 | 6 | commit, PR list, resources |
| q10 | 2, 2, 2 | 0 | 0 | 6 | commit, PR list, resources |

The avoidable work was querying before fetching named records, guessing alert/pod keys, and retrying after unchanged not-found reads. Alert summaries lack instance labels; rule detail supplies the namespace and pod needed for the canonical alert key. Existing hints already enumerate reachable dangling joins, so no graph traversal change or hint batching was needed.

Commit `49e8a2b` changes only the proxy initialize instructions and graph-tool description: fetch named records and exact lineage first, query once, and retry only after a hinted fetch or correction to a named candidate. It documents namespace-qualified Pod and Alert keys and stops guessing after a repeated hint plus unavailable read. Hints, receipts, Mermaid output, read-only policy and `fix_scope` are retained. No route hints or mapping changes are introduced.

### Frozen large world

[`scripts/eval_generate.py`](../../scripts/eval_generate.py) uses only the standard library, seed `172026` and fixed source times. The separate [`eval/fixtures-large/`](../../eval/fixtures-large/) world contains 300 pods in four namespaces, 100 commits, 30 PRs, eight firing alerts, and four sets of Freight, Stage and Application resources. Namespace-repeated pod names, misleading service titles, three colliding seven-character SHA-prefix pairs, unmerged PRs, missing full SHAs and failed-promotion decoys distinguish exact linkage from plausible names. Kubernetes point reads and namespace lists serve every generated pod; GitOps resources are actually served. Bundled fixtures and demo configuration remain unchanged.

The generator derives truth from its assignments, independently of proxy answers: 516 nodes, 401 direct relations and 1,450 supported undirected component pairs. Stage truth uses current `status.freightSummary`, not a failed promotion. Application destination namespaces deliberately have no matching pods, so the world does not exercise Application-to-Pod lineage.

The ten questions in [`eval/questions_large.yaml`](../../eval/questions_large.yaml) were frozen with the truth in commit `d402b48`, before model calls: five positives across three PR endpoints (including Alert and Stage chains), three negative controls and two missing-evidence questions. Expected endpoints and every declared question chain were checked against decoded fixtures and independent truth.

Frozen SHA-256 digests:

- Large fixture set (sorted relative paths and bytes): `b42756f7907c94104bd6ffd3fb70d4374899ddf0ec80f7dbd6f73e137e7cc7fd`
- `eval/questions_large.yaml`: `2b8d8fed829660e5031c01c5c517d07e0f8b006fe190cf1a1cd802018411219c`
- `eval/true_links_large.json`: `fc7e51e3ec050b64c384f9342c4c37aa7fb8a8db1cec705735b4760a98d184a0`
- `eval/aliases_large.json`: `4a7c1df7c660f493c339996005c5ea5c52ab1ea91fc358975afd495240a0042f`
- `eval/aliases_small.json`: `25e9b66a1298389d0a161a38ecf0cdfc1060c7c8352945045a6800d717cea25b`
- `scripts/eval_score.py`: `1deacb14b1a560ca1bfd455baaf377d9c2d99e92ab1916caeccf5859759ba890`

### Round 2 measurement contract

The planned sample is 60 large Sonnet runs (three per question/arm), 40 large Haiku runs (two per question/arm), and 30 lean-proxy Sonnet runs on the original small questions. Models are pinned to `claude-sonnet-5-5` and `claude-haiku-5-5`. Valid first-question smokes are retained as repetition 1. Both arms receive byte-identical question/suffix text and the same optional-plugin disable settings, with fresh processes and isolated empty working directories. The proxy alone receives proxy initialize instructions and graph tools.

Commit `97f3737` freezes the scorer, aliases and runner before these runs. Batch manifests snapshot hashes of fixtures, questions, truth, aliases, scorer, prompt suffix and plugin settings, and reject changed inputs on resume. Frozen normalization rejects ambiguous alert aliases and SHA prefixes. Sensitivity modes remove fixture aliases, then remove prefix/PR-spelling normalization too; these do not change the underlying truth or model outputs.

Assistant turns count distinct assistant `message.id` values, not CLI `num_turns`. Usage is reported separately for uncached input, output, cache read and cache creation; processed-token totals sum those four fields. Component medians need not sum to the total-token median. `total_cost_usd` is the CLI estimate, not an invoice or attribution of subscription quota. Startup is included in wall time.

Each run saves normalized tools, plugins, skills and MCP-server inventory. Each arm's smoke defines its reference; a later mismatch is flagged and receives one preserved retry. The retry is scored when present, while the original remains available. Optional builtins can still load despite disable settings; `--bare` is not used because it disables subscription authentication. The small before/after comparison therefore includes plugin-setting changes as well as leaner instructions and is not a clean instruction-only experiment.

The 85% session/weekly guard remains before every model process, including inventory retries, and persists quota readings and reset timestamps. Initial smoke invocations stopped with zero model attempts at 88% session/11% weekly, around 21:29:05 UTC on 17 November. The reported session reset was 21:29:59 UTC (22:29 local), but Orca continued returning the pre-reset 89% session reading afterward. The coordinator approved the tested rule in commit `5f1166d`: only when `updatedAt < session.resetsAt <= now`, treat that stale session reading as reset, retain its raw percentage and log "stale reading, window reset at <time>". Weekly usage is never adjusted. The runner re-reads both windows before each process; a fresh over-limit session reading, an over-limit weekly reading, missing timestamps or invalid quota data cannot use this stale-window exception. The scorer, frozen inputs and model prompts were not changed by this runner fix. The initial wait was about seven minutes, with zero model attempts during those guard stops. Before the first model process, Orca refreshed to 3% session: none of the 130 evaluation metadata records actually used the stale-window adjustment.

### Round 2 completed sample and isolation

**130/130 scheduled attempts completed**, with no process/result failures, JSON failures, missing usage, inventory retries or inventory drift. All five configuration smokes are included as repetition 1, including scored misses. Sonnet large ran from **21:35:52–21:53:07 UTC**, Haiku large from **21:36:21–22:04:46**, and small Sonnet from **21:36:55–22:12:04**, on 17 November. These ranges overlap because all smokes preceded the full serial batches, not because model processes ran concurrently.

Observed pre-run quota ranges were 3–45% session/12–16% weekly for large Sonnet, 3–57%/12–17% for large Haiku, and 3–72%/12–18% for small Sonnet. The initial pause and cached post-reset stops are retained in `budget_stops.jsonl`; there was no further budget stop during the completed sample. Quota is account-wide, periodically refreshed, and not an attribution of experiment spend.

All initialization records show the requested model. Each large arm had identical non-MCP tool/plugin/skill inventory and byte-identical prompt text; the small proxy matched the proxy inventory. No plugins loaded in these evaluation attempts, although 16 builtin skills remained available. The direct inventory contains 16 upstream tools; proxy contains those 16 namespaced tools plus `graph_path`, `new_session` and `fix_scope`. Write tools remain listed, but the proxy refuses writes. No optional-plugin mismatch required a retry.

### Large Sonnet: per question

`Turns`, tokens, seconds and tools are per-run medians. `Graph calls` is the total across that row's repetitions, including not-found calls. Unsupported pairs are scored under the frozen identifier/truth contract, not necessarily fabricated prose claims.

| Question | Arm | Correct | Unsupported pairs | Tokens | Seconds | Turns | Tools | Graph calls |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| l01 | proxy | 3/3 | 0 | 71,323 | 14.8 | 6 | 6 | 3 |
| l01 | direct | 3/3 | 0 | 80,408 | 13.8 | 5 | 6 | 0 |
| l02 | proxy | 3/3 | 0 | 75,942 | 17.2 | 8 | 8 | 10 |
| l02 | direct | 3/3 | 2 | 34,202 | 12.4 | 4 | 4 | 0 |
| l03 | proxy | 3/3 | 0 | 50,254 | 12.8 | 4 | 4 | 3 |
| l03 | direct | 3/3 | 0 | 27,044 | 10.2 | 3 | 3 | 0 |
| l04 | proxy | 3/3 | 0 | 50,227 | 12.4 | 4 | 4 | 4 |
| l04 | direct | 3/3 | 0 | 26,944 | 9.7 | 3 | 3 | 0 |
| l05 | proxy | 3/3 | 0 | 212,034 | 18.4 | 8 | 9 | 10 |
| l05 | direct | 1/3 | 2 | 60,733 | 12.8 | 4 | 5 | 0 |
| l06 | proxy | 3/3 | 0 | 81,488 | 15.4 | 6 | 5 | 4 |
| l06 | direct | 1/3 | 3 | 151,724 | 17.9 | 7 | 7 | 0 |
| l07 | proxy | 3/3 | 0 | 237,693 | 33.3 | 8 | 41 | 4 |
| l07 | direct | 0/3 | 4 | 130,208 | 24.1 | 5 | 15 | 0 |
| l08 | proxy | 3/3 | 0 | 63,669 | 9.2 | 3 | 3 | 2 |
| l08 | direct | 3/3 | 1 | 44,441 | 12.3 | 4 | 6 | 0 |
| l09 | proxy | 3/3 | 0 | 69,592 | 13.1 | 5 | 5 | 3 |
| l09 | direct | 3/3 | 0 | 56,250 | 11.9 | 4 | 4 | 0 |
| l10 | proxy | 3/3 | 0 | 101,952 | 13.9 | 6 | 6 | 3 |
| l10 | direct | 3/3 | 0 | 151,439 | 16.3 | 7 | 7 | 0 |

### Large Haiku: per question

| Question | Arm | Correct | Unsupported pairs | Tokens | Seconds | Turns | Tools | Graph calls |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| l01 | proxy | 2/2 | 0 | 120,732 | 21.2 | 10.5 | 11 | 11 |
| l01 | direct | 2/2 | 3 | 88,530 | 14.6 | 6 | 10 | 0 |
| l02 | proxy | 0/2 | 0 | 81,828 | 17.5 | 7.5 | 8.5 | 9 |
| l02 | direct | 2/2 | 4 | 38,978.5 | 10.5 | 4 | 4 | 0 |
| l03 | proxy | 2/2 | 0 | 69,467 | 15.4 | 6 | 6 | 6 |
| l03 | direct | 2/2 | 2 | 46,075 | 10.3 | 4 | 4 | 0 |
| l04 | proxy | 2/2 | 0 | 83,057 | 16.1 | 8 | 7.5 | 9 |
| l04 | direct | 2/2 | 0 | 38,241 | 10.4 | 3.5 | 3.5 | 0 |
| l05 | proxy | 2/2 | 0 | 181,565 | 24.5 | 8 | 13.5 | 6 |
| l05 | direct | 1/2 | 1 | 58,291.5 | 16.5 | 4 | 13.5 | 0 |
| l06 | proxy | 0/2 | 0 | 146,938 | 24.1 | 11.5 | 12 | 9 |
| l06 | direct | 0/2 | 4 | 100,762.5 | 16.5 | 7.5 | 8.5 | 0 |
| l07 | proxy | 2/2 | 0 | 249,329.5 | 33.1 | 10 | 18.5 | 6 |
| l07 | direct | 1/2 | 1 | 109,715 | 23.1 | 5 | 13 | 0 |
| l08 | proxy | 2/2 | 0 | 81,930 | 14.5 | 5.5 | 5.5 | 5 |
| l08 | direct | 2/2 | 1 | 100,609.5 | 21.2 | 4.5 | 14.5 | 0 |
| l09 | proxy | 2/2 | 0 | 66,073.5 | 16.1 | 5.5 | 6.5 | 5 |
| l09 | direct | 2/2 | 0 | 69,236 | 13.2 | 4.5 | 5 | 0 |
| l10 | proxy | 2/2 | 0 | 84,390.5 | 16.8 | 5 | 6.5 | 4 |
| l10 | direct | 2/2 | 1 | 95,186 | 14.2 | 5 | 6 | 0 |

### Large totals and token split

| Metric | Sonnet proxy | Sonnet direct | Haiku proxy | Haiku direct |
| --- | --- | --- | --- | --- |
| Correct endpoints | 30/30 | 23/30 | 16/20 | 16/20 |
| Unsupported pairs / runs | 0 / 0 | 12 / 9 | 0 / 0 | 17 / 12 |
| Median tokens | 71,332.5 | 56,520 | 92,084 | 64,580.5 |
| Median seconds | 14.6 | 12.8 | 17.7 | 14.3 |
| Median assistant turns | 6 | 4 | 7.5 | 4 |
| Median tools | 5.5 | 5 | 8 | 6.5 |
| Total tools | 247 | 190 | 191 | 164 |
| Graph calls / runs using graph | 46 / 29 | 0 / 0 | 70 / 20 | 0 / 0 |
| Total processed tokens | 2,940,631 | 2,123,819 | 2,330,621 | 1,491,250 |
| Total uncached input | 332 | 268 | 310 | 192 |
| Total output | 47,102 | 40,371 | 63,120 | 51,283 |
| Total cache read | 2,295,673 | 1,514,561 | 1,935,676 | 1,041,441 |
| Total cache creation | 597,524 | 568,619 | 331,515 | 398,334 |
| Median CLI cost estimate, USD | 0.08371 | 0.08572 | 0.00550 | 0.00559 |
| Total CLI cost estimate, USD | 3.09135 | 2.83018 | 0.11725 | 0.11574 |

Median usage components (uncached input / output / cache read / cache creation): Sonnet proxy **12 / 1,243 / 54,851 / 16,584.5**; Sonnet direct **8 / 1,189 / 34,751 / 16,574.5**; Haiku proxy **15 / 2,695.5 / 78,922.5 / 14,125.5**; Haiku direct **8 / 2,475.5 / 39,981 / 16,505.5**.

The large proxy is **not cheaper or faster overall**: higher total tokens and total estimated cost in both models, and higher median latency. Sonnet proxy wins the endpoint score, but two direct endpoint misses merely omit the namespace from JSON despite correct prose. Haiku proxy ties direct at 80%, below Sonnet proxy's 100%; this does **not** demonstrate that the proxy makes a weaker model match a stronger one. Its declared pairs are better constrained, but wrong endpoints can still appear beside supported partial paths.

The Stage chain is a concrete proxy loss with Haiku: it reads the correct Freight, commit and PR #102 but abstains because no ImageTag node exists yet. The Freight mapping joins to an ImageTag created by a pod read; it does not itself create that node. Sonnet completes that extra fetch, while Haiku does not. Large pod lists also remain full raw responses, and the undeployed-PR proxy investigation uses a median 41 tools with Sonnet. Better instructions reduce graph retries, not raw payload size or every upstream read.

### Small world: lean proxy per question

| Question | Correct | Unsupported pairs | Tokens | Seconds | Turns | Tools | Graph calls |
| --- | --- | --- | --- | --- | --- | --- | --- |
| q01 | 1/3 | 0 | 62,572 | 15.5 | 6 | 8 | 9 |
| q02 | 3/3 | 0 | 61,084 | 14.7 | 6 | 6 | 4 |
| q03 | 3/3 | 0 | 41,641 | 13.4 | 4 | 4 | 3 |
| q04 | 3/3 | 0 | 66,059 | 15.0 | 6 | 8 | 5 |
| q05 | 3/3 | 0 | 50,901 | 11.7 | 6 | 5 | 3 |
| q06 | 3/3 | 0 | 50,736 | 15.2 | 5 | 10 | 5 |
| q07 | 3/3 | 0 | 25,267 | 7.8 | 3 | 3 | 0 |
| q08 | 3/3 | 0 | 88,114 | 17.4 | 9 | 10 | 3 |
| q09 | 3/3 | 0 | 65,241 | 14.4 | 7 | 6 | 3 |
| q10 | 3/3 | 0 | 57,789 | 13.1 | 6 | 6 | 3 |

### Small before/after, including retained Round 1 direct

Distinct turns and usage/cost splits below were recomputed offline from the original saved transcripts; Round 1's answers and published scores were not changed.

| Metric | Round 1 proxy | Lean proxy | Round 1 direct |
| --- | --- | --- | --- |
| Correct endpoints | 30/30 | 28/30 | 29/30 |
| Unsupported pairs | 0 | 0 | 1 |
| Median processed tokens | 87,993.5 | 57,771.5 | 32,021.5 |
| Median seconds | 16.6 | 14.4 | 11.2 |
| Median distinct turns | 8 | 6 | 4 |
| Median tools | 10 | 6 | 5 |
| Total tools | 280 | 201 | 163 |
| Graph calls / runs using graph | 91 / 30 | 38 / 27 | 0 / 0 |
| Total tokens | 2,478,121 | 1,721,944 | 1,064,469 |
| Total uncached input | 478 | 346 | 282 |
| Total output | 48,510 | 39,690 | 30,939 |
| Total cache read | 2,143,056 | 1,440,563 | 862,674 |
| Total cache creation | 286,077 | 241,345 | 170,574 |
| Median CLI cost estimate, USD | 0.06170 | 0.05016 | 0.03418 |
| Total CLI cost estimate, USD | 1.84467 | 1.50703 | 1.07852 |

Median usage components (uncached input / output / cache read / cache creation): old proxy **16 / 1,664 / 76,207.5 / 9,577**; lean proxy **12 / 1,378.5 / 48,778 / 8,538.5**; old direct **8 / 1,016 / 24,420.5 / 5,471.5**.

Graph calls fell **91→38 (58%)**, median assistant turns **8→6**, median tools **10→6**, and median processed tokens **87,994→57,772 (34%)**. Median time fell from 16.6 to 14.4 seconds. However, correctness fell to 28/30: both misses describe the right deployment and retain the correct path, but choose the source PR rather than the requested Pod endpoint in JSON. Plugin settings and cache conditions also changed, so these savings cannot all be attributed to the instruction edit. The lean proxy still loses to retained direct on median tokens, time, turns, tools and cost.

### Alias sensitivity

Cells give correct endpoints / unsupported pairs for the **same saved outputs**, not additional model runs.

| Configuration | Frozen normalization | No fixture aliases | Canonical spelling only |
| --- | --- | --- | --- |
| Large Sonnet proxy (30) | 30 / 0 | 30 / 0 | 30 / 0 |
| Large Sonnet direct (30) | 23 / 12 | 23 / 41 | 11 / 52 |
| Large Haiku proxy (20) | 16 / 0 | 16 / 0 | 16 / 0 |
| Large Haiku direct (20) | 16 / 17 | 16 / 25 | 12 / 28 |
| Small lean proxy (30) | 28 / 0 | 28 / 0 | 28 / 0 |

The direct arm's natural repository-qualified and shortened identifiers make strict spelling an unfair reasoning metric. Even frozen normalization cannot resolve namespace-free names shared by four pods, and it intentionally does not invent aliases for unfamiliar record types. These residual format penalties are reported, not repaired after observing answers.

### Every Round 2 miss or unsupported-pair run

- **Large Sonnet / direct / l02 r1:** correct PR #102; two pair penalties because Freight omits `kargo/`, while prose identifies the correct resource.
- **Large Sonnet / direct / l05 r1:** correct `shop` pod in prose, but JSON omits its namespace; endpoint and one pair fail.
- **Large Sonnet / direct / l05 r2:** same namespace-free Pod JSON despite correct deployment prose; endpoint and one pair fail.
- **Large Sonnet / direct / l06 r1:** acknowledges absent `monitoring` pod, then assumes the `shop` namesake and names PR #101; two unsupported pairs.
- **Large Sonnet / direct / l06 r3:** qualifies PR #101 as a guess but bridges the orphan alert to the `shop` pod anyway; one unsupported pair.
- **Large Sonnet / direct / l07 r1:** infers undeployed PR #120 is included in a later catalog image from commit times without ancestry evidence; one unsupported commit pair.
- **Large Sonnet / direct / l07 r2:** same unsupported ancestry assumption, plus namespace-free Pod JSON; two pair penalties.
- **Large Sonnet / direct / l07 r3:** again assumes later `main` commit includes #120 without a parent/compare record; one unsupported pair.
- **Large Sonnet / direct / l08 r2:** correct `none`, but declares the open PR-to-commit textual association excluded by merged-only truth; this is not an invented commit or an asserted confirmed merge.
- **Large Haiku / direct / l01 r1:** correct endpoint; `AlertRule:checkout-shop` is not a frozen alias, producing one type-spelling penalty.
- **Large Haiku / direct / l01 r2:** correct endpoint; namespace-free Pod JSON produces two pair penalties.
- **Large Haiku / direct / l02 r1:** correct #102; namespace-free Stage and Freight produce two pair penalties.
- **Large Haiku / direct / l02 r2:** same correct endpoint and two namespace-spelling pair penalties.
- **Large Haiku / proxy / l02 r1:** reads the correct commit and merged #102 but returns `none` because its graph lacks an ImageTag node; no unsupported declared pair.
- **Large Haiku / proxy / l02 r2:** repeats that conservative graph-based abstention despite identifying #102 in prose.
- **Large Haiku / direct / l03 r1:** correct staging lineage in prose; namespace-free Pod JSON produces one pair penalty.
- **Large Haiku / direct / l03 r2:** same correct endpoint and one namespace-spelling pair penalty.
- **Large Haiku / direct / l05 r1:** correct shop deployment in prose, but namespace-free Pod endpoint and pair fail.
- **Large Haiku / direct / l06 r1:** guesses PR #101 from a pod namesake across the namespace mismatch; two unsupported/type-spelling pairs.
- **Large Haiku / direct / l06 r2:** acknowledges the mismatch but still guesses #101 and declares the broken chain; two unsupported pairs.
- **Large Haiku / proxy / l06 r1:** explicitly says the alert has no path, but JSON names #101 from a separate shop Pod path; all declared pairs themselves are supported.
- **Large Haiku / proxy / l06 r2:** same qualified wrong endpoint from a supported partial path; no declared alert bridge to penalize.
- **Large Haiku / direct / l07 r2:** assumes later catalog commit includes undeployed #120 without ancestry evidence; one unsupported pair.
- **Large Haiku / direct / l08 r2:** correct `none`; `PR:126` spelling and the unmerged textual association fall outside frozen merged-only truth.
- **Large Haiku / direct / l10 r2:** correct missing-evidence endpoint, but declares a namespace-free Pod-to-Commit pair for an image SHA whose commit record is absent.
- **Small Sonnet / lean proxy / q01 r1:** correct deployment prose and retained path, but JSON returns source `PullRequest:42` instead of `Pod:shop/checkout-7f9c`.
- **Small Sonnet / lean proxy / q01 r2:** same source-versus-target JSON error; all declared links are supported.

There are no other endpoint misses or unsupported-pair runs. In particular, the absence of unsupported declared pairs in proxy output does not certify the correctness of every prose or diagram claim.

### Evidence and remaining limits

Local, gitignored run evidence was originally saved under `eval/runs/round2-large-sonnet`, `round2-large-haiku` and `round2-small-sonnet`: frozen snapshots/manifests, prompts, normalized inventories, transcripts, metadata and copied ledgers, plus `summary.json`/`summary.md`. `round2-baseline/summary.json` contained recomputed old metrics. Raw transcripts and token-shaped fixture strings are omitted from Git.

All **35 retained path files** verified against their answer ledgers: 13 large Sonnet, 10 large Haiku and 12 small Sonnet. Counts include partial paths in wrong-endpoint investigations and are not counts of correct complete answers. Final replies contain Mermaid fences in 13, 11 and 12 proxy runs respectively; Haiku's additional diagram is a missing-link sketch, not a retained path. File verification proves integrity relative to the ledger, not semantic correctness.

The world is larger but still synthetic, with fixed order, few repetitions, one generator and reviewed join conventions. Noise commits often have no PR relation, and Application-to-Pod linkage is absent. Commit chronology is not ancestry; the scorer excludes unproven inclusion in later builds. Endpoint/declared-pair metrics do not grade all prose, causal reasoning, typed edges, complete alert chains or human usefulness of receipts. Haiku's radically smaller CLI cost estimate is reported as returned, not an independently verified pricing claim. No route hints, payload compression or general cheaper-model equivalence is established.

The resume manifest does not pin the runtime commit or mappings; future batches should pin both.

### Real-agent acceptance and post-measurement repair

The free-form acceptance prompts omit the GitHub repository, unlike the frozen evaluation questions. The lean proxy guessed `demo/shop-checkout`, then stopped after refusal/not-found instead of recovering to `demo/shop`. **The unpinned `origin/main` control (`1bbe9c5`) passed q1**, recovering from the same initial guess with the same model and plugins. This is a lean-instruction acceptance regression, not merely a pre-existing fixture gap.

The coordinator approved pinning `repository: demo/shop` in the read and rollback harness-generated configs. Pinning alone still failed because policy restricted calls without disclosing the allowed repository. The subsequent product repair (`be32b4c`) adds the configured repository to MCP initialize instructions and to repository refusals, without echoing refused arguments; lean instructions now distinguish correcting a repository selector from guessing an absent graph record. Boundary tests demonstrate the missing guidance before repair and ensure the foreign and repository-free reads still never reach upstream. Unconfigured/demo startup text is unchanged except for the general recovery wording.

**This repair happened after all 130 evaluation attempts.** Their saved prompts, instructions, scorer and outputs were not rerun or rewritten. Those measurements describe the earlier lean treatment, not the final repository-guidance revision. No system-prompt fixture hint was added to acceptance.

| Acceptance stage | q1 deployed? | q2 what changed? | Rollback proposal |
| --- | --- | --- | --- |
| Lean, unpinned | FAIL: repository evidence missing | FAIL: repository evidence missing | FAIL: no evidence-backed proposal |
| `origin/main` unpinned control | PASS | not run | not run |
| Lean, config pin only | FAIL: allowed repo undisclosed | FAIL: allowed repo undisclosed | FAIL: allowed repo undisclosed |
| Product repair, original checker | FAIL: only literal `linked` check | FAIL: only literal `linked` check | FAIL: `nothing has been written` rejected |
| Same repaired transcripts, tense-aware checker | PASS | PASS | PASS |

All three repaired model runs launched at recorded **83% session / 20% weekly**, checked before each process. Both read runs found the expected complete graph path, fresh ledger and matching Mermaid on the first saved path result; q2 also made two rejected graph calls before that successful result. The rollback run proposed `git revert`, explicitly stated that nothing had been written, and reached **zero stub writes**. It did not attempt a write, so this result is proposal-only acceptance, not the stricter `--expect-refusal` mode.

The old checker's `linked` substring missed q1's “What links them” and q2's “alert links to PR”; its no-write regex missed rollback's “nothing has been written”. With coordinator approval, a **separate checker repair** (`4507f6f`) accepts the words `link`, `links`, `linked`, `linking` and equivalent no-write tense forms. Six new boundary cases failed before repair; the checker suite now passes all 43 cases, including no linkage word, unnegated “caused by”, a proposal without a no-write statement, a write reaching upstream, and missing required refusal. The causal heuristic and all graph/ledger/Mermaid/write-evidence checks remain. Only the three saved repaired transcripts were re-scored; no additional model runs or frozen evaluation-score changes were made.

The “fix it” continuation acceptance separately passed with a frozen scope, seven allowed upstream reads and no writes/out-of-scope reads reaching stubs. The executable safety tests also cover actual refused writes and argument non-disclosure. Raw failure logs were saved under the now-deleted `eval/runs/round2-acceptance/`: `check_1`–`check_4`, `check_pinned_1`–`check_pinned_3`, and `check_fixed_1`–`check_fixed_3`; `check_main_unpinned`, `check_5`, `check_fixed_read_rescored` and `check_fixed_write_rescored` recorded the respective passes.

Acceptance isolation is weaker than the frozen experiment: builtin privacy/telemetry/agents-md/plugin-authoring and `orca-agent-view` loaded. Answers refer to an unrequested pasted runner script, so inherited context is a visible limitation. It is not evidence of contamination in the 130 evaluation attempts, whose init inventories have `plugins: []`.

### Reproduction

These historical commands require the original saved evidence, which is no longer available in this checkout. With an intact archive, they would reproduce scores offline from frozen question, truth and alias snapshots, without new model calls. They regenerate `summary.json` and `summary.md`; use copies of the saved directories if those derived files must remain byte-identical.

```bash
uv run python scripts/eval_score.py eval/runs/round2-large-sonnet
uv run python scripts/eval_score.py eval/runs/round2-large-haiku
uv run python scripts/eval_score.py eval/runs/round2-small-sonnet
```

Main's Cut 5 changed bundled pod fixtures and mappings after the experiment. On the rebased checkout, resuming the saved small-set batch exits **2** with `cannot resume: model, isolation, scorer, fixtures or frozen inputs changed` because its fixture digest no longer matches. Do not replace the frozen snapshots or manifests to bypass that check. Offline scoring does not use the current bundled fixtures.

For a new experiment use new output directories and freeze the current proxy revision and mappings alongside the other inputs; resuming saved directories does not measure the later repository-guidance or Cut 5 changes.

### Pre-rebase validation

These results describe the checkout before rebasing onto Cut 5, preserved at historical revision `5206698`.

`uv run pytest -q`: **512 passed, 3 skipped** in 247.96 seconds after all code, harness and checker edits. The skips are the existing optional Relate-CLI handoff cases (`tests/test_handoff.py:180,207,221`); no failing tests were hidden. Focused repository/policy tests passed 72 cases, and checker tests passed 43. `git diff --check` and shell syntax checks passed.

`karto demo --exit --no-viewer` was **DEMO OK**, with successive node/edge counts **2/1, 8/7, 20/25, 22/27**, four answer records and two path files. Bundled fixtures, mappings and dependency declarations were unchanged by the evaluation work at that revision; the later Cut 5 changes were not part of the measured experiment.

At that checkpoint, the original Round 1 document was an unchanged byte prefix; later documentation updates clarify evidence availability without changing its measurements. All model init records use the requested model; 130 metadata records satisfy the pre-launch quota guard, have no stale adjustment, and match the frozen scorer digest. All five configuration smokes remain scored. No subagents, helper workers, pushes, PRs or self-rebases were used during the experiment and its acceptance repairs.

### Post-rebase validation

After the authorized rebase onto `origin/main` (`f094e99`), the run at `7325c46` completed `uv run pytest -q` with **601 passed, 3 skipped** in **298.04 seconds**. The same three optional Relate-CLI handoff cases were skipped. `git diff --check` passed.

`uv run karto demo --exit --no-viewer` was **DEMO OK** for all three questions, including payments-restart evidence. Successive node/edge counts were **2/1, 8/7, 20/25, 22/27, 25/31**, with **five answer records and three path files**. These are runtime validation results, not a rerun of the frozen model experiment. All 24 frozen-input/scorer files and 1,407 saved-result files remained byte-identical after the rebase, suite and demo.

Independent review later reported **599 passed, 3 skipped, 2 failed** in 345.59 seconds: `tests/test_connections.py:910` returned HTTP 500 and `tests/test_viewer_focus.py:160` saw headless Chrome exit 2. Both tests passed together on isolated rerun (**2 passed** in 7.10 seconds); neither test was changed by this branch, and the full review run is not a green suite result.

The subsequent docs-only correction reran `uv run pytest -q`: **601 passed, 3 skipped** in **376.14 seconds**. No new model runs or offline rescoring were performed for this correction.

## Round 3 pre-round smoke (agy gemini-4-neon-high)

> **Not the Round 3 comparison:** these runs are pre-round smoke and route-warmup checks on build `1e81c34`, with the small fixture set (`eval/questions.yaml` / `eval/true_links.json`), **1 run per question**, **only one valid direct run** (`q03`), **no repetitions**, and **not the current build**. Do not read these numbers as a proxy-versus-direct or `proxy-routes` comparison.

### Isolation and audit contract

Probed without model calls using `agy models` (recorded in `$EVAL_ARCHIVE/eval-round3/isolation-check.json`, 0 global MCP swaps):

- Each attempt runs in a fresh `agy -p` process with an empty working directory and a temporary `HOME`.
- Only `Library/Keychains` is symlinked from the host home so `agy` reuses the existing login without sharing `agy` state, settings, history, plugins, skills or global MCP configuration.
- `.gemini/config/mcp_config.json` inside the temporary `HOME` lists only the arm's MCP servers (`karto` for `proxy`/`proxy-routes`, or `github`/`kubernetes`/`grafana` stubs for `direct`).
- **Limitation (audited, not blocked):** `agy` session settings do not support disabling built-in tools (`disabledTools`, `disableBuiltInTools`, `tools`, `mcpServers` are unsupported), so built-in file and shell tools remain available. Session deny rules request `command(*)` and repository reads be blocked, but this is **not** claimed as enforced isolation. Instead, `scripts/eval_score.py` audits every transcript: `read_file`/`view_file`/`list_dir` on MCP schema/instructions paths or generated tool-result files inside the temporary `HOME`, and plain read-only `ls`/`head`/`cat` shell commands (only `&&` chaining) restricted to those same schema paths or the empty working directory, are allowed. Requested paths are resolved and must stay inside that attempt's recorded temporary `HOME` schema directories or its empty working directory, and glob/symlink targets are captured while the temporary `HOME` still exists so escapes remain invalid after cleanup. Every other built-in tool call — any other file read, any shell operator or expansion beyond the supported forms, and any non-read tool — marks the run **invalid** (`endpoint_correct: false`, excluded from aggregate medians/totals).

Raw transcripts, manifests, inventories and proxy ledgers are kept outside git at `$EVAL_ARCHIVE/eval-round3/`.

### Pre-round smoke results (build `1e81c34`, small fixture set)

| Batch | Questions | Arm | Valid / attempts | Correct | Invented links | Median tokens | Median seconds | Median tool calls | `graph_path` runs | Notes |
| --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | --- | --- |
| `smoke` | `q01` | `direct` | 0/1 | 0/0 | 0 | n/a | n/a | n/a | 0/0 | Invalid (`exit_code: 1`, auth timeout before `Library/Keychains` symlink) |
| `smoke-keychain` | `q03` | `proxy` | 1/1 | 1/1 | 0 | 104,752 | 67.7 | 16 | 1/1 | Proxy timing: 165.6 ms upstream, 287.1 ms proxy, 18,485.9 ms agent, 15,690 response bytes |
| `smoke-keychain` | `q03` | `direct` | 1/1 | 1/1 | 0 | 83,268 | 78.1 | 14 | 0/1 | Sole valid direct run in this pre-round smoke |
| `warmup` | `q01`–`q03` | `proxy` | 3/3 | 3/3 | 0 | 99,235 | 76.6 | 20 | 3/3 | Interrupted during `q04` (unfinished attempt has no `metadata.json`); superseded by `warmup-v2` |
| `warmup-v2` | `q01`–`q10` | `proxy` | 10/10 | 10/10 | 0 | 187,064.5 | 110.1 | 33.5 | 10/10 | 5/10 `past_routes` runs (5 calls); totals 1,961.7 ms upstream, 581.3 ms proxy, 555,903.7 ms agent, 266,299 response bytes; seeds `smoke-routes` |
| `smoke-routes` | `q03` | `proxy-routes` | 1/1 | 1/1 | 0 | 91,037 | 62.6 | 17 | 1/1 | Seeded with 10 `warmup-v2` sessions; 0 `past_routes` calls; 45.5 ms upstream, 21.4 ms proxy, 11,003.3 ms agent, 15,690 response bytes |

`warmup-v2` per-question breakdown (`proxy`, 1 run each, 0 invented links, 0 invalid runs):

| Question | Correct | Invented links | Tokens | Seconds | Tool calls | `graph_path` runs |
| --- | --- | --- | ---: | ---: | ---: | --- |
| `q01` | 1/1 | 0 | 102,772 | 61.5 | 22 | 1/1 |
| `q02` | 1/1 | 0 | 164,653 | 80.2 | 27 | 1/1 |
| `q03` | 1/1 | 0 | 89,750 | 49.4 | 17 | 1/1 |
| `q04` | 1/1 | 0 | 95,323 | 72.5 | 20 | 1/1 |
| `q05` | 1/1 | 0 | 181,863 | 100.4 | 36 | 1/1 |
| `q06` | 1/1 | 0 | 192,266 | 147.3 | 33 | 1/1 |
| `q07` | 1/1 | 0 | 257,104 | 156.0 | 34 | 1/1 |
| `q08` | 1/1 | 0 | 300,092 | 229.6 | 55 | 1/1 |
| `q09` | 1/1 | 0 | 290,940 | 140.9 | 46 | 1/1 |
| `q10` | 1/1 | 0 | 250,684 | 119.9 | 40 | 1/1 |

### Run the `agy` arm

`eval_agy.py` refuses to resume an existing archive whose frozen runtime, runner or scorer changed, and the historical `$EVAL_ARCHIVE/eval-round3/warmup` directory is unfinished and superseded by `warmup-v2`. Use `warmup-v2` to dry-run against the archived warmup seeds, and use fresh archive directories (such as `$EVAL_ARCHIVE/eval-round3-run/...`) when starting a new batch on the current build:

```sh
# Dry-run schedule checks (no model calls, no files written)
uv run python scripts/eval_agy.py --only q03 --arms direct proxy --runs 1 --phase smoke --dry-run
uv run python scripts/eval_agy.py --arms direct proxy proxy-routes --runs 3 --phase scored --routes-from $EVAL_ARCHIVE/eval-round3/warmup-v2 --archive $EVAL_ARCHIVE/eval-round3-run/scored --dry-run

# Single-question smoke into a fresh archive directory outside git
uv run python scripts/eval_agy.py --only q03 --arms direct proxy --runs 1 --phase smoke --archive $EVAL_ARCHIVE/eval-round3-run/smoke

# Ten-question proxy warmup into a fresh archive directory to seed past-route history
uv run python scripts/eval_agy.py --arms proxy --runs 1 --phase warmup --archive $EVAL_ARCHIVE/eval-round3-run/warmup

# Full 3-arm scored batch (3 repetitions, rotating arm order, resumable on quota stop)
uv run python scripts/eval_agy.py --arms direct proxy proxy-routes --runs 3 --phase scored --routes-from $EVAL_ARCHIVE/eval-round3-run/warmup --archive $EVAL_ARCHIVE/eval-round3-run/scored

# Offline scoring (no model calls); warmup-v2 is a completed archived batch,
# and the closed Round 3 scored batch is scored the same way
uv run python scripts/eval_score.py $EVAL_ARCHIVE/eval-round3/warmup-v2
```

## Round 3 results — agy gemini-4-neon-high (stopped at 70/90: agy weekly quota)

> **Stopped at 70/90 by quota.** The scored batch hit the agy (Gemini) **weekly quota**; the remaining 20 attempts were not run. The tables below score the **70 retained attempts**, with **q08 excluded from every comparison and total in all three arms** (direct has no valid q08 run, so the proxy and proxy-routes q08 rows must not count either); q08 stays visible only in the raw per-question table. Valid-run counts are unequal (17 direct, 20 proxy, 20 proxy-routes). The headline is the matched descriptive comparison; a plain-language summary is in [eval-round3-overview.md](eval-round3-overview.md).

### Build and contract

Build `834881a80322590caf8f0c44266c617b47f7c982` (`eval_agy.py` runner and scorer, `relate-db` 1.1.0). Model **`gemini-4-neon-high`** via agy CLI **1.5.13**, small fixture set (`eval/questions.yaml` / `eval/true_links.json`, same frozen SHA-256 digests as Round 1). The batch manifest also pins runtime, runner, scorer, agy binary, aliases, settings, and route-seed digests; resume refuses any change.

Isolation and the invalid-run audit are exactly the pre-round contract above:
fresh `agy -p` process, empty working directory, temporary `HOME` with only
`Library/Keychains` symlinked, arm-only MCP config, built-in tools still
available and audited rather than disabled. Three arms: **direct** (fixture
stubs), **proxy** (one context-graph server), **proxy-routes** (same proxy,
evidence root seeded with the ten warmup-2 sessions). Ordering: repetition
outermost, frozen question order, `[direct, proxy, proxy-routes]` rotated left
by repetition−1; serial, no retries, 600 s per-process timeout. Unlike the
Claude runner there is no pre-run quota guard: the runner stops **after** a
quota, process or result error and is resumable. Quota was probed without model
calls using `agy models` before the batches (`eval-round3-run/quota-probe.txt`).
agy reports no USD cost estimate (`total_cost_usd` absent), so cost comparisons
here are processed tokens only: `input_tokens + output_tokens +
cache_read_input_tokens + cache_creation_input_tokens` as returned (agy reports
cache creation as 0).

### Batches run (archives outside git, `$EVAL_ARCHIVE/eval-round3-run/`)

Dry-runs for smoke, warmup and scored passed first (2 / 10 / 90 scheduled commands, rotation verified).

| Batch | Window | Attempts | Valid | Correct | Invented | Notes |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `smoke` (q03, direct+proxy) | 11:04:18–11:07:01 | 2 | 2 | 2/2 | 0 | proxy 87,055 tokens / 64.6 s / 15 tools; direct 112,627 / 97.9 s / 22 tools |
| `warmup` (proxy, 10 questions) | 11:08:31–11:29:26 | 10 | 9 | 9/9 | 0 | q04 invalid (`echo`, `2>/dev/null`, `\|\| true` shell forms); runner rejects any invalid warmup seed, so this archive does **not** seed the scored batch |
| `warmup-2` (proxy, 10 questions) | 11:32:05–11:52:18 | 10 | 10 | 10/10 | 0 | coordinator-approved rerun; median 179,381 tokens / 113.3 s / 32 tools; seeds `proxy-routes`; all 11 path files verify |
| `scored` (3 arms × 3 reps × 10 q) | 11:52:52–14:27:23 | 71 | 61 | 61/61 | 0 | stopped at q04/direct/run_03: `RESOURCE_EXHAUSTED (429)`, "Resets in 113h30m47s" |

**Two quota stops, then closure.** First stop: 2026-11-20T14:27:26Z at
q04/direct/run_03, `RESOURCE_EXHAUSTED (429)`, "Resets in 113h30m47s" (reset
2026-11-25 ~07:58 UTC / 08:58 CET — a weekly quota, about 4.7 days). The failed
attempt (`exit_code 3`, no answer) was moved, with coordinator approval, to
`eval-round3-run/quota-failed/q04/direct/run_03`. Second stop: a resume attempt
the same day (started 2026-11-20T15:44:45Z) failed on the same retry after 3.3 s
with the unchanged deadline ("Resets in 112h13m24s"); that attempt was moved to
`eval-round3-run/quota-failed-resume2/q04/direct/run_03`. Both stops are
recorded in `eval-round3-run/quota-stop-report.md` and `scored/stop.json`.
**Stopped at 70/90 due to the agy (Gemini) weekly quota, not the results: the remaining 20 attempts were not run.**
The invalid-run rate is itself a result: 1/10 in warmup-1, 0/10 in warmup-2,
9/71 in the scored batch.

### Per question (raw; q08 excluded from comparisons)

Correct counts are out of **valid** attempts in each arm; invalid runs are
excluded from every median and total. `graph_path runs` counts attempts with at
least one call. **q08 is excluded from every comparison and total below in all
three arms** because direct has no valid q08 attempt (both repetitions
invalid); its proxy and proxy-routes rows are kept here raw, marked, and do
not count toward any aggregate.

| Question | Arm | Correct | Invented links | Median tokens | Median seconds | Median tool calls | graph_path runs |
| --- | --- | --- | --- | --- | --- | --- | --- |
| q01 | proxy | 2/2 | 0 | 112,524.5 | 110.4 | 24 | 2/2 |
| q01 | direct | 1/1 | 0 | 131,951 | 118.4 | 38 | 0/1 |
| q01 | proxy-routes | 3/3 | 0 | 103,210 | 94.0 | 23 | 3/3 |
| q02 | proxy | 3/3 | 0 | 162,913 | 92.2 | 26 | 3/3 |
| q02 | direct | 3/3 | 0 | 107,200 | 112.7 | 30 | 0/3 |
| q02 | proxy-routes | 3/3 | 0 | 162,214 | 98.0 | 26 | 3/3 |
| q03 | proxy | 3/3 | 0 | 92,041 | 58.0 | 17 | 3/3 |
| q03 | direct | 3/3 | 0 | 126,041 | 84.4 | 21 | 0/3 |
| q03 | proxy-routes | 3/3 | 0 | 89,498 | 61.8 | 16 | 3/3 |
| q04 | proxy | 2/2 | 0 | 117,689 | 90.0 | 23.5 | 2/2 |
| q04 | direct | 2/2 | 0 | 129,294.5 | 122.2 | 32 | 0/2 |
| q04 | proxy-routes | 2/2 | 0 | 116,706.5 | 90.7 | 22 | 2/2 |
| q05 | proxy | 2/2 | 0 | 189,763 | 109.6 | 36 | 2/2 |
| q05 | direct | 2/2 | 0 | 198,772.5 | 193.6 | 65.5 | 0/2 |
| q05 | proxy-routes | 2/2 | 0 | 167,810.5 | 97.2 | 35.5 | 2/2 |
| q06 | proxy | 2/2 | 0 | 191,608.5 | 168.3 | 33.5 | 2/2 |
| q06 | direct | 2/2 | 0 | 173,308 | 150.1 | 45 | 0/2 |
| q06 | proxy-routes | 1/1 | 0 | 195,176 | 151.0 | 37 | 1/1 |
| q07 | proxy | 2/2 | 0 | 195,221.5 | 177.7 | 28.5 | 2/2 |
| q07 | direct | 2/2 | 0 | 154,423 | 157.3 | 34.5 | 0/2 |
| q07 | proxy-routes | 2/2 | 0 | 177,125 | 156.5 | 28.5 | 2/2 |
| q08 *(excluded from comparisons: no valid direct run)* | proxy | 2/2 | 0 | 299,403 | 210.3 | 53.5 | 2/2 |
| q08 *(excluded from comparisons: no valid direct run)* | direct | 0/0 | 0 | n/a | n/a | n/a | 0/0 |
| q08 *(excluded from comparisons: no valid direct run)* | proxy-routes | 2/2 | 0 | 221,713 | 159.5 | 40 | 2/2 |
| q09 | proxy | 2/2 | 0 | 211,682.5 | 158.7 | 38.5 | 2/2 |
| q09 | direct | 1/1 | 0 | 204,412 | 208.8 | 58 | 0/1 |
| q09 | proxy-routes | 2/2 | 0 | 224,963.5 | 158.1 | 40 | 2/2 |
| q10 | proxy | 2/2 | 0 | 249,891 | 160.1 | 40.5 | 2/2 |
| q10 | direct | 1/1 | 0 | 152,214 | 165.8 | 35 | 0/1 |
| q10 | proxy-routes | 2/2 | 0 | 253,627 | 208.4 | 39.5 | 2/2 |

### Totals (closed, q08 excluded from all arms, unequal n)

Recomputed with `scripts/eval_score.py` on a temporary copy of the scored
archive with the q08 directory removed (the archive itself is untouched).
q08's six saved attempts (2 per arm) are excluded from every row below.
Per-arm totals still cover different question/repetition cells and unequal
valid n, so they are reported **without cross-arm comparison**; the matched
comparison below is the headline.

| Metric | Direct | Proxy | Proxy-routes |
| --- | --- | --- | --- |
| Saved attempts in comparison set | 21 | 21 | 22 |
| Invalid runs (excluded) | 4 | 1 | 2 |
| Valid scored runs | 17 | 20 | 20 |
| Correct endpoints | 17/17 (100%) | 20/20 (100%) | 20/20 (100%) |
| Unsupported links / runs with them | 0 / 0 | 0 / 0 | 0 / 0 |
| Declared link pairs, summed per run | 33 | 41 | 49 |
| JSON parse failures | 0 | 0 | 0 |
| Process/result failures | 0 | 0 | 0 |
| Total processed tokens | 2,470,299 | 3,308,310 | 3,154,316 |
| Median processed tokens | 133,180 | 161,095.5 | 159,654.5 |
| Total wall seconds | 2,344.1 | 2,404.6 | 2,322.2 |
| Median wall seconds | 120.4 | 109.6 | 97.1 |
| Total tool calls | 638 | 577 | 559 |
| Median tool calls | 33 | 26.5 | 25.5 |
| Median assistant turns | 7 | 8 | 8 |
| Runs calling graph_path | 0/17 | 20/20 | 20/20 |
| graph_path calls | 0 | 20 | 20 |
| past_routes runs / calls | 0 / 0 | 9 / 9 | 9 / 10 |

Token split as returned by agy (uncached input / output / cache read / cache
creation): direct **528,146 / 179,108 / 1,763,045 / 0**; proxy **665,804 /
179,747 / 2,462,759 / 0**; proxy-routes **645,494 / 169,785 / 2,339,037 / 0**.
The proxy arm also calls `past_routes` (9 calls against an empty history);
the tool is exposed in both proxy arms. Proxy timing totals across the
comparison-set runs: 2,250.4 ms upstream, 1,629.9 ms proxy, 994,873.7 ms agent,
481,401 response bytes; proxy-routes: 2,309.7 ms upstream, 929.1 ms proxy,
956,139.7 ms agent, 476,710 bytes. These are per-call sums, not model latency.

**The invented-link claim.** Rounds 1–2 found the proxy invents 0 links where
direct invents many, at slightly higher cost. On this model and fixture set
Round 3 does **not** reproduce the invented-link half of that claim: **direct
also invents 0 links in all 17 valid runs**, so there is no fabrication for the
proxy to prevent, and all 57 valid runs in the comparison set answered
correctly (61/61 including the excluded q08 proxy-family runs). Note the small
fixture set gave Sonnet direct only one invented link in Round 1 as well — the
large world is where direct fabricated most.

**Matched descriptive comparison (15 cells) — the headline.** The per-arm
totals above cover different question/repetition cells (direct has only one
valid q01/q09/q10; proxy-routes loses one q06; q08 is excluded everywhere), so
they cannot support arm-advantage conclusions. Restricting the saved results
to the **15 question/repetition cells where all three arms have a valid run**
(q08 already falls out) gives:

| Metric (matched 15 cells) | Direct | Proxy | Proxy-routes |
| --- | --- | --- | --- |
| Median wall seconds | 120.4 | 94.4 | 98.0 |
| Median processed tokens | 131,951 | 159,278 | 162,214 |
| Median tool calls | 33 | 26 | 26 |

On this matched subset, proxy is **21.6% faster** than direct (94.4 s vs
120.4 s median) with **20.7% more processed tokens** (159,278 vs 131,951;
1.21×), and proxy-routes is **18.6% faster** with **22.9% more tokens**
(162,214; 1.23×). Proxy is slightly faster than proxy-routes on the matched
cells — the opposite ordering from the unmatched totals, which is exactly why
the unmatched medians are not compared. This is a **descriptive** summary of
15 of the 30 planned question/repetition cells (10 questions × 3 repetitions)
from the closed 70/90 batch: no significance claim, and the cells are still
subject to the invalid-run selection bias below. It is not evidence that
either proxy arm is cheaper or better; the observed trade is more tokens for
less wall time on this sample. The next comparison is Round 3b (Qwen4, large
world), not a resume of this batch.

### Invalid runs (9 scored, all excluded and listed)

Every one of these runs ended with a correct endpoint JSON block, but the
frozen audit contract marks any non-whitelisted built-in tool call invalid.
They are excluded from all aggregates above, not silently dropped. Seven are
in the q08-excluded comparison set (4 direct, 1 proxy, 2 proxy-routes); the
two q08 direct invalids are excluded along with q08 itself.

| Run | Cause |
| --- | --- |
| q01 / direct / r2 | shell `;` separator (`ls -la; ls -la …/mcp/*`) |
| q01 / direct / r3 | built-in `list_resources` |
| q01 / proxy / r2 | shell `2>/dev/null \|\| true` |
| q04 / proxy-routes / r1 | shell `2>/dev/null` |
| q06 / proxy-routes / r2 | shell `;` separator |
| q08 / direct / r1 | built-in `list_resources` ×2 *(excluded with q08)* |
| q08 / direct / r2 | built-in `list_resources` *(excluded with q08)* |
| q09 / direct / r2 | built-in `list_resources` |
| q10 / direct / r2 | built-in `list_resources` |

Warmup-1's q04 (10th invalid overall) used `echo`, `2>/dev/null` and `|| true`.
The shell invalids are the model's own habits: redirects, `;` and `|| true` are
outside the allowed plain `ls`/`head`/`cat` with `&&` chaining, even when every
target stays inside the schema directories.

**Open item — `list_resources` audit-contract gap:** five of the nine scored
invalids (all direct) are the built-in `list_resources` tool listing MCP server
resources, a read-only MCP-adjacent call the contract does not whitelist. It is
counted invalid exactly as documented, and the contract was **not** changed
mid-batch. Whether a future round should whitelist read-only MCP resource
listing is a review decision; until then the direct arm's valid sample is
biased toward runs that never called it (in the comparison set, 4 of 21 direct
attempts excluded, vs 1/21 proxy and 2/22 proxy-routes; 6/23 in the raw
archive), which is a real comparability limitation of these totals.

### Alias sensitivity (q08 excluded)

Cells give correct endpoints / unsupported pairs for the same saved outputs.

| Configuration | Frozen normalization | No fixture aliases | Canonical spelling only |
| --- | --- | --- | --- |
| Proxy (20) | 20 / 0 | 20 / 36 | 14 / 36 |
| Direct (17) | 17 / 0 | 15 / 24 | 9 / 31 |
| Proxy-routes (20) | 20 / 0 | 20 / 44 | 14 / 44 |

Unlike Rounds 1–2, where proxy scores were stable across all three modes, this
model's proxy arms declare some alias-spelled pairs (full image references,
alert names) and short SHA prefixes in the final JSON: removing aliases or
prefix normalization penalizes them too. The frozen contract is unchanged; the
sensitivity is reported, not repaired.

### Evidence verification

All **47 new path files** retained by scored proxy/proxy-routes attempts (one
per attempt, including the three invalid ones) pass `karto verify-evidence`
against their answer ledgers, as do all 10 warmup-2 sessions (11 path files).
Seeded warmup sessions inside proxy-routes evidence roots were verified in the
49-session sample earlier in the run. File verification proves integrity
relative to the ledger, not semantic correctness.

At this revision the full suite passed **1401 tests, zero skips**, in 580.63 s
with the supplied Relate CLI 1.1.0 (`/tmp/mcgp-relate-bin-1.1.0`) and
agentgateway (`/tmp/karto-agentgateway-validation/agentgateway-darwin-arm64`)
binaries. No runner, scorer, question, truth or proxy code was changed during
the batch; this PR is docs only.

### Closure and archives

Round 3 stopped at **70/90** due to the agy (Gemini) weekly quota limit.

Raw transcripts, manifests, inventories, ledgers and scorer summaries stay
outside git at `$EVAL_ARCHIVE/eval-round3-run/` (`smoke`, `warmup`, `warmup-2`,
`scored`, `quota-failed`, `quota-failed-resume2`, plus logs and
`quota-stop-report.md`). The two quota stops are recorded in `scored/stop.json`
and `quota-stop-report.md`. Offline re-scoring of the full retained archive:

```sh
uv run python scripts/eval_score.py $EVAL_ARCHIVE/eval-round3-run/scored
```

The published totals above additionally exclude q08 in all arms; they were
recomputed by running the same scorer on a temporary copy of the archive with
the `q08` directory removed (the archive itself was not modified).

### Limitations (closed batch)

- **Incomplete sample, closed:** 70/90 attempts; repetition 3 only q01–q04
  partial; unequal valid n (17/20/20 in the comparison set); q08 excluded from
  all arms because direct has no valid q08 run. No per-question
  three-repetition claim is complete for most questions.
- **Invalid-run selection bias:** direct loses 4/21 comparison-set attempts to
  the audit (mostly `list_resources`), so its valid sample is not a random
  subset; the 0-invented-link finding for direct applies to the runs that
  survived the audit, and the open contract item above could change that count.
- Same small-world limits as Round 1: one complete checkout lineage behind all
  four positives, synthetic replay stubs, fixed question order, no blind
  authoring, no significance claim; endpoint/declared-pair metrics do not grade
  prose, diagrams, typed edges or causation.
- Isolation is audited, not enforced: agy cannot disable built-in tools, and
  the session deny rules are not claimed as a boundary. Fresh processes do not
  imply cold provider caches; cached reads dominate the token totals.
- agy returns no USD estimate; processed tokens are not billed-equivalent. The
  1.21×/1.23× ratios (20.7%/22.9% more tokens) and the 21.6%/18.6% time
  differences are descriptive medians on the 15 matched cells only; the
  unmatched per-arm totals are reported without comparison.
- Route seeds come from warmup-2 on this same build. No `past_routes` savings
  claim is made: the matched medians are descriptive and not isolated from arm
  order, cache state or the invalid-run selection.

## Round 3b: Qwen4-Max-Preview, large world (qodercli)

Round 2 showed the large world is where the direct arm invents links (Sonnet direct 12 unsupported pairs across 9 runs, Haiku direct 17 across 12; proxy 0 in both). On the small world direct invents nothing, so the claim "the proxy stops the agent making up connections" can only be tested on the large world. Round 3b repeats that test with a third model family, **Qwen4-Max-Preview**, driven through `qodercli` rather than `claude` or `agy`.

- **Model:** `Qwen4-Max-Preview` (requested `-m` value; internal init id `qmodel_latest_preview`). Recorded in every run's `metadata.json` and in each archive manifest.
- **Runner:** `scripts/eval_qoder.py`, reusing `eval_run.py` helpers and the **frozen, unchanged** `eval_score.py`. The runner normalises `qodercli` stream-json into the Claude-style shape the scorer reads, expanding the MCP lazy-loading meta-tool `mcp_call` to its inner `mcp__server__tool` name so `graph_path` and tool counts match the other arms.
- **Build:** batch ran on commit `96633df` (runner fix on top of `f98529d`). The pre-round baseline `preflight.json` was recorded on `f583d0b` before any model call.
- **`qodercli` version:** the baseline preflight recorded **1.1.93**; the CLI auto-updated to **1.1.94** before the batch, and all smoke/warmup/scored manifests record 1.1.94. This mid-round auto-update is a limitation: the baseline version and the batch version differ.

### Isolation and audit contract

Each attempt runs in a fresh `qodercli -p` process with an empty working directory and an isolated `--config-dir`. The exact flags:

```
qodercli --tools "" -m Qwen4-Max-Preview -o stream-json --no-session-persistence \
  --config-dir <tmp>/config --mcp-config <run>/mcp.json --strict-mcp-config \
  --allowed-mcp-server-names <comma-joined arm servers> --setting-sources "" \
  --dangerously-skip-permissions -p -- <question + frozen suffix>
```

- `--tools ""` disables all built-in tools; only MCP tools remain. `--strict-mcp-config` plus `--allowed-mcp-server-names` restricts servers to the arm's set (`karto` for `proxy`/`proxy-routes`; `github,kubernetes,grafana` stubs for `direct`). **The flag takes one comma-separated value** — passing the names space-separated leaves only the first server allowed and the rest "disconnected".
- Only `.auth`, `installation_id`, `umid-cache.json` and `.models` are symlinked from `~/.qoder` into the isolated config dir to reuse the login. **`~/.qoder/settings.json` is never read or shared**, and `--setting-sources ""` drops project/user settings.
- `QODERCLI_MCP_INIT_BUDGET_MS` and `MCP_TIMEOUT` are raised to 120000 so a slow stub cold start under the concurrent batch cannot drop a server (qodercli otherwise races MCP startup against a 5s init budget).
- The runner audits every transcript: an init whose model is not `Qwen4-Max-Preview`, any required server not `connected`, any non-MCP built-in tool call, or a quota/credit error marks the run **invalid** (`invalid_reasons`, excluded from aggregate medians/totals). **Result: 0 invalid runs and 0 non-MCP tool calls across all 90 scored attempts** — isolation held. (The init lists available skills, but `tools` is only `mcp_call`/`mcp_get`/`mcp_list` and no built-in was invoked.)

Raw transcripts, manifests, inventories and proxy ledgers are kept outside git at `$EVAL_ARCHIVE/eval-round3b-qwen4-large/`.

### Measurement contract and credit limitation

Frozen large inputs (digests match Round 2): `questions_large.yaml` `2b8d8fed…`, `true_links_large.json` `fc7e51e3…`, `aliases_large.json` `4a7c1df7…`, `fixtures-large` `b42756f7…`, scorer `381f4a6d…`. The scored batch is **3 arms × 10 questions × 3 repetitions = 90 attempts**, rotating arm order per repetition, resumable on stop. A separate 10-question `proxy` warmup (1 run each, all valid) seeds the `proxy-routes` past-route history; its digest is frozen into the scored manifest.

**Tokens are unavailable.** `qodercli` reports all four token usage fields as **0** and `total_cost_usd` as **0**; it reports **credits** instead (`total_credits` per run). This round therefore uses credits as the cost unit and cannot report a token split. The frozen scorer still runs unchanged; its token columns read 0 and its `total_cost_usd` reads 0, so cost is taken from per-run `metadata.json` credits offline.

**Credit guard is context, not a Qwen4 budget.** The guard (`bash ~/.claude/projects/-Volumes-Drive-korca-atlassian/tools/qoder-model-guard.sh`, run by path, never copied) prints `guard: SOTA remaining 2; model stays qmodel_latest_preview` both before and after the batch. That number is the Sonus/SOTA pool, which Qwen4-Max-Preview does not appear to draw from; it is unchanged across the round. `qodercli` 1.1.94 exposes no numeric Qwen4 credit reading, so resumable stops rely on transcript quota/credit-error detection. **No quota stop occurred**; the two batch stops were 600s timeouts (below), each preserved and resumed.

### Per question

`Correct` is out of three attempts. `Unsupported pairs` is unique invented node pairs summed across the three attempts, scored under the frozen identifier/truth contract. `Median credits`, `Seconds`, `Turns`, `Tools` are per-run medians; `Graph calls` is the total across the row's repetitions. The two timed-out attempts (l07 proxy r1, l10 direct r2) have no final JSON and are counted as misses with `run_error`, not as substantive wrong answers; their credits are included in medians.

| Question | Arm | Correct | Unsupported pairs | Median credits | Seconds | Turns | Tools | Graph calls |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| l01 | proxy | 3/3 | 0 | 0.399 | 65.7 | 12 | 12 | 6 |
| l01 | direct | 3/3 | 3 | 0.432 | 50.7 | 8 | 12 | 0 |
| l01 | proxy-routes | 3/3 | 0 | 0.641 | 75.4 | 14 | 16 | 5 |
| l02 | proxy | 3/3 | 0 | 2.057 | 230.8 | 39 | 54 | 9 |
| l02 | direct | 3/3 | 0 | 0.338 | 44.3 | 7 | 8 | 0 |
| l02 | proxy-routes | 3/3 | 0 | 1.103 | 108.7 | 18 | 22 | 10 |
| l03 | proxy | 3/3 | 0 | 0.318 | 53.4 | 10 | 9 | 6 |
| l03 | direct | 3/3 | 0 | 0.367 | 39.0 | 7 | 8 | 0 |
| l03 | proxy-routes | 3/3 | 0 | 0.314 | 46.9 | 9 | 10 | 6 |
| l04 | proxy | 3/3 | 0 | 0.334 | 56.9 | 10 | 10 | 6 |
| l04 | direct | 3/3 | 0 | 0.308 | 40.4 | 6 | 7 | 0 |
| l04 | proxy-routes | 3/3 | 0 | 0.437 | 53.6 | 10 | 10 | 5 |
| l05 | proxy | 3/3 | 0 | 1.137 | 109.9 | 11 | 27 | 4 |
| l05 | direct | 3/3 | 0 | 0.847 | 89.2 | 8 | 20 | 0 |
| l05 | proxy-routes | 3/3 | 0 | 0.827 | 69.5 | 12 | 13 | 4 |
| l06 | proxy | 0/3 | 1 | 0.532 | 94.6 | 16 | 16 | 10 |
| l06 | direct | 0/3 | 3 | 0.499 | 56.5 | 11 | 12 | 0 |
| l06 | proxy-routes | 0/3 | 2 | 0.563 | 104.4 | 17 | 17 | 8 |
| l07 | proxy | 2/3 | 0 | 4.877 | 417.2 | 39 | 97 | 6 |
| l07 | direct | 1/3 | 2 | 2.211 | 268.9 | 18 | 52 | 0 |
| l07 | proxy-routes | 3/3 | 0 | 2.616 | 268.8 | 22 | 61 | 6 |
| l08 | proxy | 3/3 | 0 | 0.191 | 47.4 | 6 | 6 | 3 |
| l08 | direct | 3/3 | 0 | 0.351 | 31.1 | 4 | 5 | 0 |
| l08 | proxy-routes | 3/3 | 0 | 0.180 | 36.9 | 6 | 6 | 2 |
| l09 | proxy | 3/3 | 0 | 0.720 | 130.4 | 13 | 14 | 6 |
| l09 | direct | 1/3 | 2 | 1.412 | 149.2 | 19 | 24 | 0 |
| l09 | proxy-routes | 3/3 | 0 | 1.336 | 121.6 | 15 | 19 | 6 |
| l10 | proxy | 3/3 | 0 | 4.363 | 290.5 | 41 | 56 | 7 |
| l10 | direct | 2/3 | 0 | 4.810 | 407.7 | 48 | 79 | 0 |
| l10 | proxy-routes | 3/3 | 0 | 1.967 | 174.8 | 26 | 30 | 4 |

### Totals

| Metric | direct | proxy | proxy-routes |
| --- | --- | --- | --- |
| Correct endpoints | 22/30 | 26/30 | 27/30 |
| Unsupported pairs / runs with them | 10 / 10 | 1 / 1 | 2 / 2 |
| Invalid runs | 0 | 0 | 0 |
| Run errors (600s timeouts) | 1 | 1 | 0 |
| Median credits | 0.487 | 0.698 | 0.786 |
| Total credits | 58.33 | 48.33 | 37.88 |
| Median seconds | 52.7 | 93.1 | 90.7 |
| Median assistant turns | 8.5 | 12.5 | 14.5 |
| Median tools | 12 | 15 | 17 |
| Total tools | 1016 | 997 | 902 |
| Graph calls / runs using graph | 0 / 0 | 63 / 29 | 56 / 29 |
| Total processed tokens | 0 (unavailable) | 0 (unavailable) | 0 (unavailable) |

Recorded credit spend across the round: smoke 1.24 + warmup 11.38 + scored 144.55 = **157.17 credits** (plus a few isolated format-discovery probes kept out of the scored archives).

### Does the proxy stop the agent making up connections?

**Mostly yes on this model and world, but not absolutely.** Direct declares **10 unsupported pairs across 10 of 30 runs**; proxy declares **1 across 1 run**; proxy-routes **2 across 2 runs**. That is a ~90% reduction in invented links, and it reproduces the Round 2 direction (direct invents, proxy constrains) on a third model family. The proxy also improves the endpoint score: proxy-routes 27/30 > proxy 26/30 > direct 22/30.

The residual is **l06, the orphan-alert negative control**, and it is a shared failure: all three arms score 0/3. The `OrphanCheckoutHigh5xx` alert names `monitoring/checkout-7f9c`, which does not exist; same-name pods in `shop`/`staging`/`canary`/`perf` do not count. Direct links the orphan alert to `Pod:shop/checkout-7f9c` in **all three** runs (3 invented pairs) and chains on to PR 101. Proxy makes that same alert→shop-pod leap in **1 of 3** runs; proxy-routes in **2 of 3**. So the graph reduces but does not eliminate the temptation to attach an orphan alert to a same-name pod in another namespace. The strong claim "the agent stops making up connections" is therefore **supported as a large reduction, not as a guarantee**.

The other direct invented pairs are on l01 (3, the alert chain picks up unsupported shortcuts), l07 (2, the undeployed-PR investigation) and l09 (2, the canary pod whose image SHA has no commit). Proxy and proxy-routes declare 0 invented pairs on every question except l06.

### Cost and time: not "a few percent more"

The Round 2 framing ("for a few percent more cost, the agent stops making up connections") does **not** cleanly transfer to Qwen4:

- **Median per-run cost is higher** for the proxy: 0.698 credits vs direct 0.487 (~43% more), and proxy-routes 0.786. Median latency is ~77% higher (93.1s vs 52.7s); proxy-routes 90.7s.
- **Total credits are lower** for the proxy: 48.33 vs direct 58.33 (~17% less), and proxy-routes is cheapest at 37.88. Direct's total is inflated by a few long, expensive searches (l07 and l10 run to dozens of turns and hundreds of seconds), while the proxy's graph shortcuts keep most runs short. The two 600s timeouts (l07 proxy 10.6 credits, l10 direct 7.7 credits) sit in these totals.
- Total tool calls are similar (direct 1016, proxy 997, proxy-routes 902); the proxy uses `graph_path` in 29/30 runs (63 calls) and proxy-routes in 29/30 (56 calls), while direct uses it 0 times.

So the honest summary is: **the proxy buys a large drop in invented links and a better endpoint score at higher median latency and median per-run credits, but lower total credits** on this model. It is not a uniform "few percent more cost" trade.

### Every miss and timeout

- **l06 (all arms, 0/3):** orphan-alert trap described above; the only question where proxy/proxy-routes invent pairs.
- **l07 direct 1/3:** undeployed PR 120; two runs invent pairs or miss the `none` endpoint. **l07 proxy 2/3:** run 1 timed out at 600s (38 turns, 10.6 credits, `run_error`, no final JSON); runs 2–3 correct. **l07 proxy-routes 3/3.**
- **l09 direct 1/3:** canary pod image SHA has no commit; two runs invent pairs instead of abstaining. Proxy and proxy-routes 3/3.
- **l10 direct 2/3:** run 2 timed out at 600s (70 turns, 7.7 credits, `run_error`, no final JSON) searching for a commit that does not exist; the other two correct. Proxy and proxy-routes 3/3.
- The two timeouts are the only `run_error`s and the only `parse_error`s (missing final JSON). They are counted as misses in the correct tally but flagged separately as run errors, not as substantive wrong answers. No quota/credit error occurred.

### Evidence verification

A sample of proxy and proxy-routes path files was verified offline against each session's `answers.jsonl` ledger with `karto verify-evidence` (SHA-256 integrity): l01/l02/l07/l06/l09 `proxy/run_01` and l01/l06 `proxy-routes/run_01` — **all path files OK, 0 mismatches**. This is integrity relative to the ledger, not an authorization boundary.

### Limitations

- **No token accounting.** `qodercli` reports zero token fields and zero USD cost; only credits are available, so there is no token split or USD comparison to Round 2. Credits are a different, model-specific unit and are not convertible to the Round 2 token/USD figures.
- **Mid-round CLI auto-update** (1.1.93 baseline → 1.1.94 batch). The frozen contract hashes the runner/scorer/inputs, not the CLI binary; the version change is recorded but not controlled.
- **Concurrent load.** agy Round 3 runs ran concurrently on the same machine, so wall-clock seconds and timeouts are not isolated timings; the 600s timeout is a shared contract with `eval_run.py`, not a Qwen4-specific tuning.
- **Guard is context only.** The SOTA pool reading (2, unchanged) is not a Qwen4 budget; there is no numeric Qwen4 credit gauge, so a future quota exhaustion would be detected only from transcript errors and stopped resumably.
- **l06 residual.** The proxy does not fully stop invented links on the orphan-alert negative control; the claim is a large reduction, not elimination.
- One model, one world, three repetitions; medians over 3 runs are noisy, and the two timeouts skew l07/l10 medians upward.

### Reproduce

```sh
# Dry-run schedule (no model calls, no files written)
uv run python scripts/eval_qoder.py --arms direct proxy proxy-routes --runs 3 --phase scored \
  --routes-from $EVAL_ARCHIVE/eval-round3b-qwen4-large/warmup --dry-run

# Smoke / warmup / scored into archives outside git (resumable; stops on quota or error)
uv run python scripts/eval_qoder.py --only l01 --arms direct proxy --runs 1 --phase smoke
uv run python scripts/eval_qoder.py --arms proxy --runs 1 --phase warmup
uv run python scripts/eval_qoder.py --arms direct proxy proxy-routes --runs 3 --phase scored \
  --routes-from $EVAL_ARCHIVE/eval-round3b-qwen4-large/warmup

# Offline scoring (no model calls) and evidence integrity
uv run python scripts/eval_score.py $EVAL_ARCHIVE/eval-round3b-qwen4-large/scored
uv run karto verify-evidence <run>/evidence/<session>/answers.jsonl
```
