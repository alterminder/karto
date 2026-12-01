# Round 3 evaluation overview (agy gemini-4-neon-high)

A plain-language summary of the third evaluation round, for readers who have
not read the [full report](evaluation-log.md). Round 3 stopped at **70 of 90
planned runs** due to the **agy (Gemini) weekly quota limit**, not the results.

## What we ran

- **Model:** `gemini-4-neon-high`, driven through the agy CLI (v1.5.13), one
  fresh process per run with an empty working directory and an isolated home.
- **World:** the small synthetic fixture set — a replayed demo incident
  (checkout service, Kubernetes, GitHub, Grafana stubs) with 10 frozen
  questions and a frozen truth file of real links.
- **Three arms**, same questions, same model:
  - **direct** — the agent talks to the fixture MCP servers itself, with no
    context graph.
  - **proxy** — the agent talks to one context-graph proxy server that records
    every tool result into a graph and offers `graph_path` lookups.
  - **proxy-routes** — the same proxy, additionally seeded with the evidence
    of ten earlier warmup runs so it can suggest `past_routes`.
- **Plan:** 10 questions × 3 repetitions × 3 arms = 90 runs, serial, rotating
  arm order, 600 s timeout each.
- **Build:** `834881a80322590caf8f0c44266c617b47f7c982`. Questions, truth, runner, scorer and fixtures
  were hash-frozen before the batch and re-checked before every run.

## What happened

1. **Smoke**: q03 in direct and proxy, 2/2 correct — plumbing check.
2. **Warmup 1**: 10 proxy runs to build route history; 9 valid, 1 invalid (q04 used shell forms the audit contract forbids). The runner refuses invalid seeds, so this archive was not used.
3. **Warmup 2**: rerun, 10/10 valid and correct; these ten sessions seed the proxy-routes arm.
4. **Scored batch**: 71 attempts saved before the first **weekly-quota stop** (`RESOURCE_EXHAUSTED 429`). The failed attempt was moved aside, not deleted.
5. **Second stop**: a resume attempt hit the same quota limit, concluding Round 3 at **70/90** runs.

## Results

All numbers below come from the offline scorer on the retained archive, with
**q08 excluded from every comparison and total in all three arms** (direct
has no valid q08 run — both its attempts were invalid — so the proxy-family
q08 runs must not count either). That leaves 64 attempts in the comparison
set: 57 valid, 7 invalid.

**Correctness and invented links.** Every valid run answered with the correct
endpoint: direct **17/17**, proxy **20/20**, proxy-routes **20/20**. An
"invented link" is a claimed relationship the truth file does not support:
**0 in every arm** (including the excluded q08 runs, 61/61 correct overall).

**Invalid runs.** The audit contract allows only schema/result file reads and
plain `ls`/`head`/`cat` with `&&` chaining; anything else makes a run invalid
and excludes it from aggregates. Nine scored runs were invalid (plus one in
warmup 1):

| Arm | Invalid (comparison set) | Why |
| --- | ---: | --- |
| direct | 4 of 21 | shell `;` separator (1); built-in `list_resources` (3) |
| proxy | 1 of 21 | shell `2>/dev/null \|\| true` |
| proxy-routes | 2 of 22 | shell `2>/dev/null` (1); shell `;` (1) |

Two further direct invalids (`list_resources`) sit in the excluded q08. All
nine invalid runs still produced correct endpoint JSON; they are excluded for
contract violations, not wrong answers.

**Matched comparison (the headline).** Per-arm totals cover different
questions and repetitions, so they are not compared directly. Instead we look
only at the **15 question/repetition cells where all three arms have a valid
run** (of the 30 planned cells; q08 already falls out):

| Median over the 15 matched cells | Direct | Proxy | Proxy-routes |
| --- | ---: | ---: | ---: |
| Wall time (seconds) | 120.4 | 94.4 | 98.0 |
| Processed tokens | 131,951 | 159,278 | 162,214 |
| Tool calls | 33 | 26 | 26 |

- **Proxy vs direct:** about **22% faster** (21.6%: 94.4 s vs 120.4 s) and
  about **21% more tokens** (20.7%: 159,278 vs 131,951, 1.21×).
- **Proxy-routes vs direct:** about **19% faster** (18.6%: 98.0 s) and about
  **23% more tokens** (22.9%: 162,214, 1.23×).

The trade on this sample: the proxy arms spend more tokens to finish sooner.
agy reports no USD estimate, so "cost" here means processed tokens only.

## What this shows — and what it does not

- **No arm invented links on this model and world.** Rounds 1–2 (Sonnet,
  Haiku) showed direct fabricating links that the proxy did not; Round 3 does
  **not** reproduce that gap — direct also invented 0. There was no
  fabrication for the proxy to prevent. The small world gave Sonnet direct
  only one invented link in Round 1 too; the large world is where direct
  fabricated most.
- **The proxy arms trade more tokens for less wall time** on the matched
  cells. That is a description of this sample, not a demonstrated advantage.
- **Small matched sample, no significance claim.** 15 cells, one model, one
  small synthetic world, one incident lineage behind all positive answers.
- **Invalid-run selection bias.** Direct loses 4 of 21 comparison-set attempts
  to the audit (mostly the `list_resources` built-in), so its surviving runs
  are not a random subset; the 0-invented finding applies to those survivors.
- **q08 is excluded** from all comparisons and totals because direct has no
  valid q08 run; its raw proxy-family rows remain visible in the full report.
- The batch is **closed at 70/90**; repetition 3 is incomplete for most
  questions, and no per-question three-repetition claim is made.

## Open items

- **`list_resources` audit-contract gap:** five of the nine scored invalids
  (all direct) are the read-only built-in `list_resources` call, which the
  frozen contract does not whitelist. It was counted invalid as documented
  and the contract was not changed mid-batch; whether to whitelist read-only
  MCP resource listing is a review decision for a future round.
- **Round 3b (Qwen4, large world)** is the next comparison — a different model
  on the larger fixture set where earlier rounds saw direct fabricate most.

## Where the evidence is

Everything raw stays outside git, in an external archive directory (e.g. `$EVAL_ARCHIVE/eval-round3-run/`):

- `smoke/`, `warmup/`, `warmup-2/`, `scored/` — transcripts, prompts, MCP
  configs, manifests, inventories, evidence ledgers and path files per run.
- `quota-failed/` and `quota-failed-resume2/` — the two quota-failed attempts,
  moved aside (not deleted).
- `quota-stop-report.md` and `scored/stop.json` — the two quota-stop records.
- Logs: `scored.log`, `scored-resume.log`, `dryrun-*.log`, `pytest.log`.

Re-score offline (no model calls):

```sh
uv run python scripts/eval_score.py $EVAL_ARCHIVE/eval-round3-run/scored
```

The published totals additionally exclude q08 in all arms: run the same
scorer on a temporary copy of the archive with the `q08` directory removed
(the archive itself is never modified). Full tables, the invalid-run audit,
alias sensitivity, evidence verification and limitations are in the
[Round 3 section of evaluation.md](evaluation-log.md#round-3-results--agy-gemini-4-neon-high-stopped-at-7090-agy-weekly-quota).