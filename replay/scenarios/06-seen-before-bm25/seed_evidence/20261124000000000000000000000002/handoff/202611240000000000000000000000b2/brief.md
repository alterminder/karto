# Fix brief (synthetic seed derived from scenario 02 — dated observation)

- **Provenance**: Synthetic brief derived on `2026-11-24T17:15:00Z` from recorded run `02-oomkill-crashloop`.
- **Seed Run ID**: `20261124000000000000000000000002`
- **Scope ID**: `202611240000000000000000000000b2`
- **Path file**: `path_0001.rl` (`sha256=7992e3d3b4d8871336339fbda80a73342cd05e719c34ae0fe81a69e67a795fae`)
- **Linked path**: partial: Pod shop/payments-9a1b -> ImageTag ghcr.io/demo/shop-payments:40c4770202821f32b6da336e22f1dfb6263e542f (2 nodes, 1 hops); stops at Commit 40c4770…

## Observed facts from source run 02

- Pod `shop/payments-9a1b` was observed in `CrashLoopBackOff` with `restartCount: 7`, last terminated with `OOMKilled` (exit code 137) against a `512Mi` memory limit.
- Warning Events recorded `OOMKilling` (2026-11-15T10:06:00Z) and `BackOff` (2026-11-15T10:07:00Z) on `shop/payments-9a1b`.
- Previous-container logs (`pods_log`, `previous=true`) reported heap usage reaching `448Mi` and `498Mi` / `512Mi`, `GC unable to reclaim unbounded invoice cache`, and `MemoryError: failed to allocate 64 MiB for settlement batch #4821 (rss=509Mi, limit=512Mi)`.
- No Prometheus working-set metric query was run in the source recording.

## Proposed fix & verification

1. Bound or evict the in-memory invoice cache and cap settlement batch buffers, or raise the container memory limit above `512Mi` as a temporary mitigation.
2. Re-check live pod status (`restartCount`, `OOMKilled`), Events, and logs before acting.
3. Note: this brief is a synthetic dated observation derived from an earlier recording, not current live cluster state.
