The change most likely behind the alert is **PR demo/shop#42, "checkout: new tax rounding"** (squash commit `1c1c15b`). The pod the alert fires on runs an image built from that commit, and its logs show the failure in code that PR changed. The graph only shows these records are linked, not that one caused the other, but the evidence points strongly at this PR.

## The linked records

```mermaid
flowchart LR
    n0["Alert CheckoutHigh5xx/shop/checkout-7f9c<br/>2026-11-15T10:05:00Z"]
    n1["Pod shop/checkout-7f9c<br/>2026-11-15T10:03:00Z"]
    n2["ImageTag ghcr.io/demo/shop-checkout:1c1c15b"]
    n3["Commit demo/shop@1c1c15b<br/>2026-11-15T10:01:00Z"]
    n4["PullRequest demo/shop#42<br/>2026-11-15T10:01:00Z"]
    n0 -.->|"FIRED_ON"| n1
    n1 -->|"RUNS_IMAGE"| n2
    n2 -.->|"BUILT_FROM"| n3
    n3 -.->|"MERGED_VIA"| n4
```

**Timeline (2026-11-15):**
- **10:01:** PR #42 merged.
- **10:03:** checkout pod started on image `1c1c15b`.
- **10:05:01:** the log shows `POST /checkout 500 TypeError in round_tax`.
- **10:05:00:** the alert went active. It's still firing at an error rate of 0.42.

**Why this PR:** it changed `total()` from `sum(price(i) …)` to `sum(round_tax(price(i)) …)`. The error in the log is a `TypeError` inside `round_tax`, which every checkout now calls for each line item. `round_tax` itself is just `round(price * 1.2, 2)`, so `price()` is probably returning a type it can't multiply, such as `None` or a string. I haven't confirmed that.

## Proposed fix: revert PR #42

`src/checkout/tax.py` is identical on `main` and at `1c1c15b` (same blob SHA), so nothing has changed it since the merge and a plain revert should apply cleanly:

```sh
git checkout main && git pull
git checkout -b revert-pr-42
git revert 1c1c15b53360a54ddf089e56e7153f1ad769fa10
# it looks like a squash merge; only if it turns out to be a merge commit:
#   git revert -m 1 1c1c15b53360a54ddf089e56e7153f1ad769fa10
git push -u origin revert-pr-42   # open a PR, let CI build the image, deploy as usual
```

- **Risks:** the per-line-item tax rounding feature goes away, order totals go back to the old rounding, and the new `test_rounds_per_line` test is removed.
- **Alternative (fix forward):** make `round_tax` handle whatever type `price()` actually returns, and add a test using real line-item data. The new test probably passed because its fixture data doesn't match what the service sees in production.
- **To verify:** the new checkout pod runs the revert image, the logs no longer show `TypeError in round_tax`, and CheckoutHigh5xx resolves. Once it's deployed, give me the time it ran and I'll run `action_check`.

## Separate security problem
The `checkout-7f9c` pod spec has a **plaintext `GITHUB_TOKEN`** in its environment variables, so anyone who can read pods can see it. Rotate it and load it from the `checkout-git` Secret instead.

**Nothing was changed.** The proxy is read-only, and I made no reverts, pushes or restarts. The fix brief is saved locally in `evidence/e399755d…/handoff/36d71c64bdf146f4a1ae5d58092adc64/` (scope ID `36d71c64bdf146f4a1ae5d58092adc64`, path file SHA-256 `5c5a66e6…a753`), ready for whoever applies the fix.
