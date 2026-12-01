The `payments` pod is running out of memory on startup, and Kubernetes keeps restarting it.

**What the live state shows (`payments-9a1b`, namespace `shop`)**
- **Status:** `CrashLoopBackOff`, with 7 restarts. Its last exit was code **137, reason `OOMKilled`**, between 10:05:30 and 10:06:00Z on 2026-11-15.
- **Memory:** it asks for 128Mi and is capped at **512Mi**.
- **Events:** `OOMKilling` at 10:06:00Z ("Memory limit reached"), then `BackOff` at 10:07:00Z.
- **Logs from the run before the last restart** show memory climbing until the kill:
  ```
  10:05:35 loaded settlement queue pending=18420
  10:05:48 WARN heap usage 448Mi approaching 512Mi limit while buffering batch #4821
  10:05:55 WARN heap usage 498Mi / 512Mi, GC unable to reclaim unbounded invoice cache
  10:05:58 ERROR MemoryError: failed to allocate 64 MiB for settlement batch #4821 (rss=509Mi)
  10:05:59 FATAL out of memory allocating settlement buffer; killed (exit 137)
  ```

**What's going on:** when the service starts, it loads a backlog of about 18.4k pending settlements. Its invoice cache has no size limit, and the garbage collector can't free it. About 30 seconds in, it hits 512Mi while building settlement batch #4821. The crash doesn't clear the queue, so each restart probably hits the same batch and dies the same way.

**What's linked in the session graph** (links only, not proof of cause):
```mermaid
flowchart LR
    n0["Pod shop/payments-9a1b<br/>2026-11-15T09:43:00Z"]
    n1["ImageTag ghcr.io/demo/shop-payments:40c4770"]
    n2["Event shop/payments-9a1b/BackOff<br/>2026-11-15T10:07:00Z"]
    n3["Event shop/payments-9a1b/OOMKilling<br/>2026-11-15T10:06:00Z"]
    n0 -->|"RUNS_IMAGE"| n1
    n2 -.->|"EVENT_ON"| n0
    n3 -.->|"EVENT_ON"| n0
```
The chain stops at the image. Its tag is commit `40c4770202821f32b6da336e22f1dfb6263e542f`, but GitHub reports no repository named `demo/shop-payments`. So I couldn't tell which code change added the unbounded cache, or whether a recent deploy did. That's missing data, not evidence that nothing changed. Searching past incidents found nothing similar.

**Options**
1. **Quick relief:** raise the memory limit (for example to 1Gi) so the backlog can drain. This only buys time if the cache really grows without limit.
2. **Real fix:** cap or evict the invoice cache, or process the settlement queue in smaller pieces.
3. **Check the code history:** if you tell me which GitHub repo builds `shop-payments`, I'll look up commit `40c4770` and its PR to see whether it introduced the cache or the batching.

I haven't changed anything; this connection is read-only.
