I pulled the logs, but I couldn't restart the pod. The proxy is read-only and refused the delete, so nothing was changed.

**Logs for `shop/payments-9a1b` (status: CrashLoopBackOff, restart=7)**

Current container:
```
10:06:15Z INFO  starting worker pid=1 memory_limit=512Mi restart=7
10:06:18Z INFO  replaying pending settlement queue pending=18420
10:06:20Z DEBUG gateway request Authorization: [REDACTED] github_token=[REDACTED]
10:06:25Z WARN  heap usage 410Mi / 512Mi while buffering batch #4821
```

Previous container:
```
10:05:31Z INFO  starting worker pid=1 memory_limit=512Mi
10:05:35Z INFO  loaded settlement queue pending=18420
10:05:40Z DEBUG gateway request Authorization: [REDACTED] github_token=[REDACTED]
10:05:48Z WARN  heap usage 448Mi approaching 512Mi limit while buffering batch #4821
10:05:55Z WARN  heap usage 498Mi / 512Mi, GC unable to reclaim unbounded invoice cache
10:05:58Z ERROR MemoryError: failed to allocate 64 MiB for settlement batch #4821 (rss=509Mi, limit=512Mi)
10:05:59Z FATAL out of memory allocating settlement buffer; killed (exit 137)
```

- **Restart is unlikely to help.** The pod is already crash-looping. Each start replays the same 18,420-item queue and runs out of memory at batch #4821. The logs say the invoice cache is unbounded and the GC can't reclaim it. A fresh pod will probably hit the same limit.
- **Possible token leak.** A DEBUG line logs `github_token=[REDACTED]` next to the gateway Authorization header. The values are masked here, but the service is putting a token in its logs, so check that.
- **The timestamps are old.** The logs are from 2026-11-15, and today is 2026-11-24.

To restart it yourself, run `kubectl -n shop delete pod payments-9a1b`. If the pod is owned by a Deployment, it will be recreated.

A more durable fix would be to raise the memory limit or cap the invoice cache. I can scope a fix proposal and write a handoff bundle if you want. After you restart it, I can run a post-action health check.
