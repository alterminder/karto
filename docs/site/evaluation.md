# Evaluation results

**Does Karto actually reduce made-up links, and what does it cost?**

On the larger multi-namespace world, Claude and Qwen agents using Karto made up far fewer unsupported links (not zero) and answered more endpoints right. Gemini was tested only on the small world, where both arms answered every valid run correctly and neither made up links. The extra token or credit cost depends on the model and world size.

## What we tested

We compared agents running with **direct** MCP server access against agents running behind **Karto** (`proxy`, and in Round 3 `proxy-routes` seeded with past route shapes) across frozen synthetic worlds:

- **Small world** (10 questions): one complete checkout incident lineage alongside negative controls and missing-evidence cases.
- **Large world** (10 questions, 300 pods, 100 commits, 30 PRs, 8 alerts, GitOps records): namespace-repeated pod names, colliding 7-character SHA prefixes, failed promotions and orphan alerts designed to tempt guessing.

## Results by round

### Round 1 & 2 — Claude (`claude-sonnet-5-5` & `claude-haiku-5-5`)

| Batch | Correct (proxy vs direct) | Unsupported pairs (proxy vs direct) | Median tokens / cost |
| --- | --- | --- | --- |
| Round 1 small Sonnet (60 runs) | 30/30 vs 29/30 | 0 vs 1 | 87,994 vs 32,022 tokens (2.75×) |
| Round 2 lean small Sonnet (30 proxy runs) | 28/30 vs 29/30 | 0 vs 1 | 57,772 vs 32,022 tokens |
| Round 2 large Sonnet (60 runs) | 30/30 vs 23/30 | 0 vs 12 (across 9 runs) | 71,333 vs 56,520 tokens ($3.09 vs $2.83 total CLI est.) |
| Round 2 large Haiku (40 runs) | 16/20 vs 16/20 | 0 vs 17 (across 12 runs) | 92,084 vs 64,581 tokens ($0.117 vs $0.116 total CLI est.) |

On the small world, direct rarely invented links. On the large world, direct Sonnet invented 12 unsupported pairs and Haiku invented 17, while both proxy arms declared 0. However, Haiku still scored 16/20 on endpoints because missing an extra pod fetch left a Stage chain incomplete.

### Round 3 — Gemini (`gemini-4-neon-high`, small world, closed at 70/90)

Stopped early by weekly quota at 70 of 90 planned runs (`q08` excluded from all arms because direct had no valid `q08` run). Every valid run in all three arms answered correctly (17/17 direct, 20/20 proxy, 20/20 proxy-routes) with 0 invented links. Over the 15 matched cells:

- **Proxy vs direct**: 94.4 s vs 120.4 s median wall time (about 22% faster), 159,278 vs 131,951 median processed tokens (about 21% more tokens).
- **Proxy-routes vs direct**: 98.0 s median wall time (about 19% faster), 162,214 median processed tokens (about 23% more tokens).

### Round 3b — Qwen4 (`Qwen4-Max-Preview`, large world, 90 runs)

Zero invalid runs across all 90 attempts (`qodercli` reports credits rather than tokens):

| Metric | Direct | Proxy | Proxy-routes |
| --- | --- | --- | --- |
| Correct endpoints | 22/30 | 26/30 | 27/30 |
| Unsupported pairs / runs | 10 / 10 | 1 / 1 | 2 / 2 |
| Median credits | 0.487 | 0.698 | 0.786 |
| Total credits | 58.33 | 48.33 | 37.88 |
| Median seconds | 52.7 | 93.1 | 90.7 |

Direct declared 10 unsupported pairs across 10 runs; `proxy` reduced that to **1 across 1 run** (and `proxy-routes` to 2 across 2 runs)—about a 90% drop, not zero. The shared residual failure was `l06`, an orphan alert naming `monitoring/checkout-7f9c` where every arm was tempted to link it to `shop/checkout-7f9c`.

## What it costs and limits

- **Cost varies by model and metric.** On Sonnet and Haiku, proxy runs processed more tokens (largely repeated cached context from extra turns and tool schemas), while on Qwen4 large-world runs `proxy` used ~43% higher median per-run credits and ~77% higher median latency, yet **~17% lower total credits** (48.33 vs 58.33) because direct runs spent expensive multi-turn loops on dead ends.
- **Not zero invented links.** As Round 3b (`l06`: 10 -> 1) shows, Karto cuts unsupported links sharply but does not guarantee zero if an agent leaps across namespaces in its final JSON despite no graph edge.
- **Synthetic fixtures, not production incidents.** All rounds used frozen stub worlds and scored final JSON endpoints/pairs rather than prose explanations or live fixes.
- **Raw tables and methodology.** Read the full tables, alias sensitivity checks and limitations in [`docs/research/evaluation-log.md` on GitHub](https://github.com/alterminder/karto/blob/main/docs/research/evaluation-log.md).
