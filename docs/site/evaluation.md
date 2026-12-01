# Evaluation results

Does Karto stop agents from making up links, and what does it cost? On the large test world, Claude and Qwen agents behind Karto made up far fewer unsupported links, though not zero, and found more correct answers. Gemini ran only on the small world. There, every valid run was correct in both arms, and neither arm made up a link. The extra token or credit cost depends on the model and the size of the world.

## What we tested

We compared agents with **direct** access to the MCP servers against agents behind **Karto**. In Round 3 a third arm, `proxy-routes`, also got route shapes from past runs. All rounds ran against frozen synthetic worlds:

- **Small world**, 10 questions: one complete checkout incident, plus negative controls and questions with missing evidence.
- **Large world**, 10 questions: 300 pods, 100 commits, 30 pull requests, 8 alerts and GitOps records. It repeats pod names across namespaces, has 7-character SHA prefixes that collide, and includes failed promotions and orphan alerts. Each of these tempts the agent to guess.

An unsupported pair is a link that the agent declared in its final answer, but that the fixture data doesn't support.

## Rounds 1 and 2: Claude (`claude-sonnet-5-5` and `claude-haiku-5-5`)

| Batch | Correct (proxy vs direct) | Unsupported pairs (proxy vs direct) | Median tokens / cost |
| --- | --- | --- | --- |
| Round 1 small Sonnet (60 runs) | 30/30 vs 29/30 | 0 vs 1 | 87,994 vs 32,022 tokens (2.75×) |
| Round 2 lean small Sonnet (30 proxy runs) | 28/30 vs 29/30 | 0 vs 1 | 57,772 vs 32,022 tokens |
| Round 2 large Sonnet (60 runs) | 30/30 vs 23/30 | 0 vs 12 (across 9 runs) | 71,333 vs 56,520 tokens ($3.09 vs $2.83 total CLI est.) |
| Round 2 large Haiku (40 runs) | 16/20 vs 16/20 | 0 vs 17 (across 12 runs) | 92,084 vs 64,581 tokens ($0.117 vs $0.116 total CLI est.) |

On the small world, direct agents rarely made up links. On the large world, direct Sonnet declared 12 unsupported pairs and direct Haiku declared 17. Both Karto arms declared 0. Haiku behind Karto still scored only 16/20, because a skipped pod read left a Stage chain incomplete.

## Round 3: Gemini (`gemini-4-neon-high`, small world)

The weekly quota stopped this round at 70 of 90 planned runs. Question `q08` is left out of all arms, because direct had no valid `q08` run. Every valid run in all three arms was correct: 17/17 direct, 20/20 proxy and 20/20 proxy-routes. No arm made up a link. Over the 15 matched cells:

- **Proxy against direct:** 94.4 s against 120.4 s median wall time, about 22% faster. 159,278 against 131,951 median processed tokens, about 21% more.
- **Proxy-routes against direct:** 98.0 s median wall time, about 19% faster. 162,214 median processed tokens, about 23% more.

## Round 3b: Qwen4 (`Qwen4-Max-Preview`, large world, 90 runs)

All 90 runs were valid. `qodercli` reports credits instead of tokens.

| Metric | Direct | Proxy | Proxy-routes |
| --- | --- | --- | --- |
| Correct endpoints | 22/30 | 26/30 | 27/30 |
| Unsupported pairs / runs | 10 / 10 | 1 / 1 | 2 / 2 |
| Median credits | 0.487 | 0.698 | 0.786 |
| Total credits | 58.33 | 48.33 | 37.88 |
| Median seconds | 52.7 | 93.1 | 90.7 |

Direct declared 10 unsupported pairs across 10 runs. `proxy` declared **1 across 1 run**, and `proxy-routes` declared 2 across 2 runs. That is about 90% fewer, not zero. Every arm failed on the same question, `l06`: an orphan alert names `monitoring/checkout-7f9c`, and each arm linked it to `shop/checkout-7f9c`.

## Costs and limits

- **The cost depends on the model and the measure.** Sonnet and Haiku behind Karto processed more tokens, mostly cached context repeated over extra turns and tool schemas. On the large world, Qwen4 behind Karto used about 43% more credits per run at the median and took about 77% longer. Its total credits were still **about 17% lower**, 48.33 against 58.33, because direct runs spent long multi-turn loops on dead ends.
- **Not zero invented links.** Round 3b shows it: question `l06` went from 10 to 1, not to 0. An agent can still link across namespaces in its final answer when the graph has no such link.
- **Synthetic worlds, not production incidents.** Every round used frozen fixture worlds. The scoring checked the endpoints and pairs in the final JSON, not the prose or a live fix.
- **Full data.** The complete tables, the alias checks and the method are in [`docs/research/evaluation-log.md` on GitHub](https://github.com/alterminder/karto/blob/main/docs/research/evaluation-log.md).
