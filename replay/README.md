# Recorded Incident Replay Scenarios

Each directory under `replay/scenarios/<id>/` holds a frozen, unedited recording of a real headless `claude -p` agent investigating an incident against the fixture-backed `karto` proxy:

- `scenario.yaml`: scenario metadata (`id`, `title`, `question`, `intent`, mechanically derived `recorded_outcome`, `kind`, optional `note` (plain-text intentional data gap explanation shown on the gallery card and replay header), optional `eval_id`, `model`, `recorded_at`, `mcgp_git_sha`, `run_id`, `tool_call_count`, `answer_unsupported_claims`, and optional `known_unredacted_in_transcript` / `proxy_config`).
- `transcript.jsonl`: raw `--output-format stream-json --verbose` output from `claude -p`, with only the local home directory path replaced with `~`.
- `calls.json`: ordered list of MCP tool calls extracted from the transcript (`seq`, `tool`, `arguments`, `started_at`, `ended_at`, `is_error`).
- `answer.md`: the agent's final prose answer (verbatim from the transcript's final `result` event).
- `evidence/`: the session's `karto` evidence ledger (`answers.jsonl`, `path_*.rl`, `calls.jsonl`, `policy.jsonl`, `routes.jsonl`, `action_check_*.json`, and `handoff/` if created).
- `seed_evidence/` (`06-seen-before-bm25` only): a past run derived from scenario `02-oomkill-crashloop` plus an explicitly marked synthetic fix brief used to seed `evidence_query`.

## Approved Identifiers in Raw Recordings

Because `transcript.jsonl` is preserved verbatim (beyond `HOME -> ~`), fixtures that are already committed in this repository introduce a fixed, reviewed set of public or placeholder identifiers. `tests/test_replay_scenarios.py` enforces this allowlist and fails on any email address, local home path (`/Users/<name>`, `/home/<name>`), or hostname outside it:

1. **Public repository owner metadata (from committed `fixtures/github/get_commit_config.json`, `fixtures/github/pull_request_read_17_config.json`, and `fixtures/homelab/`):**
   - GitHub login `alterminder`, numeric user ID `3813840`, profile URL `https://github.com/alterminder`, avatar URL `https://avatars.githubusercontent.com/u/3813840?v=4`, and commit author display name `Dennis J`.
   - GitHub web-flow bot metadata (`web-flow`, ID `19864447`, `noreply@github.com`) and synthetic demo author (`maya`, `Maya Chen`, ID `1001`).
2. **Approved hostnames and Kubernetes API/annotation domains (from committed fixtures and docs):**
   - `*.alter.lab` (specifically `registry.alter.lab`, already published in `fixtures/kubernetes/resources_list_freights.json`, `fixtures/homelab/`, and `README.md`).
   - Public GitHub/container hosts referenced in fixture payloads: `github.com`, `avatars.githubusercontent.com`, `ghcr.io`, `docker.io`.
   - Cluster-internal, loopback, and synthetic demo hostnames: `kubernetes.default.svc`, `127.0.0.1`, `localhost`, `*.demo` (`payments.demo`, `www.payments.demo`, `other.demo`), `*.example.com`, `*.example.invalid`.
   - Standard Kubernetes/CRD API groups and annotation domain prefixes present in resource YAML/JSON: `argoproj.io`, `*.argoproj.io`, `kargo.akuity.io`, `cilium.io`, `cert-manager.io`, `longhorn.io`, `*.k8s.io`, `*.kubernetes.io`, `monitoring.coreos.com`, `*.monitoring.coreos.com`, `demo.io`.
   - Both URL hostnames (`http(s)://...`) and bare dotted hostnames (with real TLDs such as `.com`, `.net`, `.org`, `.io`, `.dev`, `.ai`, `.app`, `.cloud`, `.lab`, `.local`, `.internal`, `.svc`, `.demo`, `.invalid`) are checked against this allowlist across decoded JSON strings, markdown answers, and evidence files.
3. **Approved email addresses (placeholders and GitHub noreply only):**
   - `*@example.com` (`maya@example.com`, `dennis@example.com`), `*@example.invalid`, and `noreply@github.com`.
4. **Documented planted credential token (`ghp_1234567890abcdefghijklmnopqrstuvwxyz`):**
   - Present in `fixtures/kubernetes/pods_get.json`, `pods_list.json`, and `pods_list_in_namespace.json` on `shop/checkout-7f9c`'s `GITHUB_TOKEN` env var.
   - By design (`src/karto/redact.py`, `tests/test_proxy_runtime.py`), pod spec env vars pass through to the agent on `pods_get`/`pods_list`/`pods_list_in_namespace`, while the proxy redacts them from the graph, ledger, `evidence/`, and all `pods_log`/`query_loki_*` responses.
   - Scenarios whose raw `transcript.jsonl` includes this planted token in a pod-spec tool result list it explicitly under `known_unredacted_in_transcript` in `scenario.yaml`. Zero credentials are permitted in `evidence/`, `answer.md`, `calls.json`, `pods_log`/`query_loki_*` tool results, or any unlisted transcript event.
