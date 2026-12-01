# Security policy

## Report a vulnerability

Report security problems privately through GitHub. Open the repository's **Security** tab and click **Report a vulnerability**. Don't open a public issue for a security problem.

Include the Karto version (`karto --version`), the steps that reproduce the problem, and what an attacker gains. We reply within 7 days.

## What counts as a security problem

Karto sits between an AI agent and systems that hold production data. These are the guarantees we treat as security boundaries:

- **No upstream writes.** Karto refuses every tool that its read-only policy doesn't allow, before the call reaches the upstream server. See [Read-only policy](docs/site/read-only-policy.md).
- **No credentials reach the agent.** Upstream tokens stay in Karto's environment, in the Connections store, or in agentgateway. Karto redacts registered credentials from tool results, the graph, the evidence ledger and its logs.
- **No raw data on disk.** Karto never writes raw tool results or raw log lines to disk. See [What is kept and what is deleted](docs/site/what-is-kept.md).
- **Scope tokens stay in scope.** `karto scope-check` refuses every call outside the signed scope of a token from `karto issue-token`, and a restart token works once.
- **Evidence matches its digest.** `karto verify-evidence` rejects a path file that doesn't match the SHA-256 in `answers.jsonl`.

A bypass of any of these is a security problem. So is a way for text inside a tool result to make Karto run a command or change its configuration.

## Out of scope

- An agent that already holds upstream credentials or shell access, and so goes around Karto.
- A local user who can rewrite both `answers.jsonl` and the path file. The digest proves integrity on disk, not who wrote the file.
- A misleading answer path built from correct records. A path shows that records are linked. It doesn't claim a cause.

## Supported versions

Only the latest release on the `main` branch gets security fixes.
