**Short answer:** a similar OOMKill has been seen before, but it was on `payments`, not `checkout`. Right now `checkout` isn't restarting.

**Current state of checkout (`shop/checkout-7f9c`)**
- It's `Running` with `restartCount: 0`. There is no previous terminated container, so the previous-logs read failed.
- The memory limit is 512Mi and the request is 128Mi.
- The image is `ghcr.io/demo/shop-checkout:1c1c15b5…`.
- I found no OOMKilled evidence for this pod.
- The pod is only 5 minutes old, and its start time is listed as 2026-11-15. If it was replaced recently, the restarts you saw may have been on an earlier pod. I can't confirm that from here.

**Past incident (dated observation, not current state)**
- A saved run from 2026-11-15 covers `shop/payments-9a1b`. That pod was in `CrashLoopBackOff` with `restartCount: 7`. It was last terminated with `OOMKilled` (exit 137) against a 512Mi limit.
- `OOMKilling` and `BackOff` Warning events were recorded for it.
- Its previous-container logs showed heap growth to 498Mi of 512Mi, `GC unable to reclaim unbounded invoice cache`, and a `MemoryError` on a 64 MiB allocation.
- That run's path stopped at a Commit, so no cause was established.

**Current payments state:** `payments-9a1b` is `CrashLoopBackOff` in the pod list now. If the restarting workload you mean is actually `payments`, this past incident is directly relevant.

**Open questions**
- Is the pod you're seeing restart really `checkout`? Do you have a different pod name or alert?
- If so, I can check Events and Loki logs for earlier `checkout` pods. I can also build a graph path from the pod to its image and commit.

I haven't changed anything. This proxy is read-only.
