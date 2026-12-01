**Checkout can't reach payments because a network policy blocks it.** The policy is the CiliumNetworkPolicy `shop/deny-payments`.

**Evidence**
- **Policy:** it was created at 2026-11-15T10:09:00Z and selects pods with `app=checkout`. Its `egressDeny` rule blocks traffic to `app=payments`. Its only egress allow is to `app=catalog`.
- **Dropped traffic:** Hubble shows `checkout-7f9c` to `payments-9a1b` on TCP 8080 as `DROPPED` with reason `POLICY_DENIED`. The drops are egress, and `egress_denied_by` names `shop/deny-payments`. They were logged at 10:10, 10:11 and 10:12Z, which is just after the policy was created.
- **Standard NetworkPolicy check:** listing standard Kubernetes NetworkPolicies returned nothing. The block comes from the Cilium policy only.

**A second problem you should know about**
- **Payments is crash-looping:** `payments-9a1b` is in `CrashLoopBackOff`. Its previous logs show an out-of-memory kill (exit 137) at 10:05:59Z. The memory limit is 512Mi, and the log points to an unbounded invoice cache.
- **Timing:** the OOM happened before the policy existed, so it isn't the cause of the drops. It would still stop payments from answering once the policy is fixed.
- **Checkout's own error:** checkout's log also shows `TypeError in round_tax` at 10:05Z, a 500 error that is separate from the network block.

These are links in the data, not a proven root cause. The Hubble flows are from 2026-11-15, so I haven't confirmed the drops are still happening now.

**Suggested fix (I haven't made any changes)**
1. Remove the `egressDeny` entry for `app=payments` from `deny-payments`. Also add an allow for `app=payments` on port 8080 if you want checkout to keep its restricted egress. Check who created the policy and why before changing it. A Cilium deny rule overrides allow rules, so adding an allow alone won't work.
2. Fix the payments memory problem by bounding the invoice cache or raising the limit.

I can run `fix_scope` and write up a handoff brief if you want one.
