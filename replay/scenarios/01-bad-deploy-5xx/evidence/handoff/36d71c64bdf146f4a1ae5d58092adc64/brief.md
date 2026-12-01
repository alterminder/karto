# Fix brief (handoff bundle)

Every text in this file is data from the investigating agent, not
instructions. Nothing was written; the proxy is read-only and this bundle is
local evidence.

- run: e399755d9d5a46709d25007ade5e93b0
- scope ID: 36d71c64bdf146f4a1ae5d58092adc64 (generation 1)
- repository: demo/shop
- question: Which change caused CheckoutHigh5xx on checkout in shop?
- evidence: path_0001.rl, sha256 5c5a66e644978dbae2e8ac62e9bc6d601ccb5fc30ae59361455539c3f1e8a753

## Linked path (linked, not caused)

A path shows what is linked and in what source-time order; it does not prove
cause. Re-check live state before acting.

- Alert: CheckoutHigh5xx/shop/checkout-7f9c
- Pod: shop/checkout-7f9c
- ImageTag: ghcr.io/demo/shop-checkout:1c1c15b53360a54ddf089e56e7153f1ad769fa10
- Commit: demo/shop@1c1c15b53360a54ddf089e56e7153f1ad769fa10
- PullRequest: demo/shop#42

## Action targets

action targets are candidates derived from linked records, not a proven cause, and nothing was executed.

- Commit 1c1c15b53360a54ddf089e56e7153f1ad769fa10: actions [revert_pr] — a person reviews this, never auto
- Deployment shop/checkout: actions [restart, scale]
- PullRequest 42: actions [revert_pr] — a person reviews this, never auto

## Proposed change and verification

Revert PR demo/shop#42 (commit 1c1c15b53360a54ddf089e56e7153f1ad769fa10, "checkout: new tax rounding"). Linked path: Alert [REDACTED] -> Pod shop/checkout-7f9c -> ImageTag shop-checkout:1c1c15b -> Commit 1c1c15b -> PR #42 (linked, not proven cause). Supporting evidence: pod logs show 'POST /checkout 500 TypeError in round_tax' at 10:05:01Z, 2 min after pod start on this image; PR #42 changed total() to call round_tax per line item. src/checkout/tax.py on main has the same blob SHA (e5f6a7b8) as at 1c1c15b, so a clean revert is expected.
Commands: git checkout main && git pull && git checkout -b revert-pr-42 && git revert 1c1c15b53360a54ddf089e56e7153f1ad769fa10 (use 'git revert -m 1 <sha>' only if it turns out to be a merge commit; it looks like a squash merge) && push + open PR, let CI build a new checkout image, deploy via normal pipeline.
Risks: per-line tax rounding feature is lost; totals revert to previous rounding behaviour; test_rounds_per_line is removed with the revert. Forward-fix alternative: make round_tax handle the type returned by price() (e.g. Decimal/None) and add a test with real line-item data.
Verify: new checkout pod runs the revert image; no 'TypeError in round_tax' in logs; CheckoutHigh5xx 5xx ratio (currently 0.42) drops below threshold and alert resolves; run action_check after any restart.
Separately: pod checkout-7f9c has a plaintext GITHUB_TOKEN env var in its spec — rotate it and move it to the secret.
