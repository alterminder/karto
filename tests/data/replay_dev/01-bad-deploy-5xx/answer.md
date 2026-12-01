I've finished the investigation and written the handoff bundle. Nothing has been changed, because this proxy is read-only.

## What I found

`checkout-7f9c` logs `POST /checkout 500 TypeError in round_tax` at 10:05:01Z. That is about two minutes after the pod started. The pod runs image `shop-checkout:1c1c15b…`, which links to commit `1c1c15b` ("checkout: new tax rounding", PR #42, merged 10:01:00Z).

The PR diff changes `total()` from `sum(price(i) …)` to `sum(round_tax(price(i)) …)`. That is the function named in the error. The path links the error to this change, but I haven't proven it is the cause. I couldn't read the full `tax.py` because that read is outside the fix scope.

```mermaid
flowchart LR
    n0["Pod shop/checkout-7f9c<br/>2026-11-15T10:03:00Z"]
    n1["ImageTag shop-checkout:1c1c15b"]
    n2["Commit demo/shop@1c1c15b<br/>2026-11-15T10:01:00Z"]
    n3["PullRequest demo/shop#35;42<br/>2026-11-15T10:01:00Z"]
    n0 -->|"RUNS_IMAGE"| n1
    n1 -.->|"BUILT_FROM"| n2
    n2 -.->|"MERGED_VIA"| n3
```

## Proposed fix (needs a person to approve)

- **Scope ID:** `a0bbe3d1a6ce423fb5d0556ab4eb001d`
- **Path SHA-256:** `39e1b764…761fa`
- **Change:** revert PR #42 with `git revert 1c1c15b53360a54ddf089e56e7153f1ad769fa10`, open a revert PR, then rebuild and redeploy checkout. The commit looks like a single squash commit, so `-m 1` shouldn't be needed. Use `git revert -m 1 <sha>` only if it turns out to be a merge commit.
- **Alternative:** fix `round_tax` forward. The `TypeError` suggests it is receiving an unexpected type, and the diff shows no handling for that.
- **Risks:**
  - The revert drops the per-line tax rounding feature and its new test.
  - It rests on one log line and a partial diff.
- **Verify:**
  - The new checkout pod logs no `round_tax` TypeError.
  - `POST /checkout` returns 2xx.
  - After the rollout, I'll run `action_check` with the restart time.

The bundle is at `/tmp/mcgp-rec/evidence/201e35c8842b4682a3d2e28063bce693/handoff/a0bbe3d1a6ce423fb5d0556ab4eb001d`.

## Other things I noticed

- `payments-9a1b` is in CrashLoopBackOff from an out-of-memory kill (exit 137, 512Mi limit, unbounded invoice cache). Nothing in the graph links it to checkout, so I'd treat it as a separate issue.
- The checkout pod spec has a plaintext `GITHUB_TOKEN` in its env. It is also pulling in the `checkout-git` secret. Move the token to a Secret and rotate it if it's real.

Tell me once the revert is merged and deployed, and I'll run the post-action check.
