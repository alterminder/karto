# Read-only OCI registry MCP server

A separate, user-run upstream for an OCI image registry (Zot in the homelab,
or any OCI Distribution API). **The context graph proxy does not bundle,
provision or deploy this server.** Run it yourself, then connect the proxy to
its address. Your own cluster deployment manifests live in `owner/gitops-config`, not in
this server.

## Why not StacklokLabs ocireg-mcp

[StacklokLabs/ocireg-mcp](https://github.com/StacklokLabs/ocireg-mcp) was
evaluated first (latest stable **v0.3.1**, 14 Oct 2026, checked 18 Nov 2026;
Apache-2.0; Streamable HTTP or SSE transport, no stdio; registry auth from an
`Authorization: Bearer` request header, `OCI_TOKEN`, `OCI_USERNAME`/`OCI_PASSWORD`
or the Docker keychain; all six tools carry `readOnlyHint: true`). It talks to
Zot read-only over the OCI Distribution API, but its tool outputs cannot drive
this mapping:

- `get_image_config` is the only source of the `org.opencontainers.image.*`
  labels and returns a bare image config: no repository, no tag and no digest
  anywhere in the result. The queried reference exists only in the request, and
  the proxy mapper maps result records only, so no `ImageDigest` record can be
  keyed and no `repository`/`tag` property can be filled.
- `get_image_info` reports `manifest.Config.Digest` as `digest` (the **config
  blob** digest, `pkg/mcp/tools.go`), not the manifest digest that Kubernetes
  records as `imageID`, and its result also omits repository and tag.
- `list_tags` returns `{"tags": [<strings>], ...}`: bare tag strings without
  repository or digest, which map to no record at all.
- Its text fallbacks name the queried reference only in Markdown prose
  (`Image information for <ref>: ...`), which the mapper cannot key either.

So neither the `ImageDigest` node (keyed by manifest digest with repository and
revision label) nor the `ImageTag -[RESOLVES_TO]-> ImageDigest` join on
repository + tag can be expressed. The smallest alternative is this read-only
server (about 200 lines, like [contrib/hubble-mcp](../hubble-mcp/README.md)),
which reads the same Distribution API and returns identified records.

## Run

From the repository root:

```sh
uv sync
OCI_REGISTRY_URL=https://registry.example.com \
  OCI_USERNAME=publisher OCI_PASSWORD=... \
  uv run python contrib/oci-registry-mcp/server.py --stdio
OCI_REGISTRY_URL=https://registry.example.com MCP_OCI_REGISTRY_SERVER_TOKEN="$TOKEN" \
  uv run python contrib/oci-registry-mcp/server.py --http --host 127.0.0.1 --port 8084
```

HTTP serves Streamable HTTP at `/mcp`; stdio is the default. Stdio has no HTTP
Authorization header, so starting stdio with `MCP_OCI_REGISTRY_SERVER_TOKEN`
set is refused rather than silently bypassing auth. Without a token, HTTP
allows any reachable caller: keep the loopback bind or restrict access through
a trusted reverse proxy/network policy.

## Configuration

| Environment variable | Meaning |
| --- | --- |
| `OCI_REGISTRY_URL` | Registry base URL, e.g. `https://registry.example.com`; required |
| `OCI_USERNAME` | Optional basic-auth user for the registry |
| `OCI_PASSWORD` | Optional basic-auth password for the registry |
| `OCI_CA_FILE` | Optional PEM CA bundle for registry TLS (lab CA) |
| `MCP_OCI_REGISTRY_SERVER_TOKEN` | Optional exact bearer token; when set, missing/wrong HTTP credentials return 401 |

## Tools and limits

Both tools carry `readOnlyHint: true` and only ever issue `GET` requests:
`/v2/<repository>/tags/list`, `/v2/<repository>/manifests/<tag>` and
`/v2/<repository>/blobs/<config digest>`.

- `list_image_tags(repository, limit)` returns `{repository, tag}` records,
  sorted, at most `limit` (default 100, max 1000). When more tags exist the
  last record is a truncation note, not a tag. Repository names and tags are
  validated against the OCI reference grammar before any URL is built; they
  are never echoed in errors.
- `get_image_info(repository, tag)` resolves one reference to a single record:
  `repository`, `tag`, `digest`, `media_type`, `created`, `labels`.
  `digest` is the **manifest** digest (the digest Kubernetes records as
  `imageID`), taken from the `Docker-Content-Digest` header or computed over the
  manifest bytes. `media_type` is the manifest's media type. `created` is the
  image config's creation time normalised to second-precision UTC. `labels`
  carries only `org.opencontainers.image.revision` and
  `org.opencontainers.image.source` when the config sets them: the rest of the
  config (env, commands, layer digests) never leaves the server. A multi-arch
  index or artifact manifest is refused with a bounded message.

Registry responses are capped at 8 MiB (larger reads are refused),
registry-supplied digests must look like `sha256:<64 hex>` before they become
URL path segments, and a redirect that changes origin is followed without the
credentials (an https -> http downgrade is refused).

## Connect to the proxy

`mappings/oci-registry.yaml` maps both tools. Pod reads already give ImageTag
its canonical registry/repository and tag. `get_image_info` can therefore join
directly without a preceding `list_image_tags`. It maps `ImageDigest` (keyed by
manifest digest) and links to a fetched Commit named by the revision label
(`BUILT_FROM_REVISION`), an alternative to the "image tag = commit SHA" convention. The revision label is the
image builder's claim, not a fact verified by the registry or the proxy, and a
base image can pass on its own label; the join only links it to a commit a
GitHub read has produced, and a label that is not a fetched commit's full SHA
links nothing. `ImageTag` resolves to `ImageDigest` on repository + tag
(`RESOLVES_TO`). `ImageDigest` is context only in `fix_scope`.

Set `registry: registry.example.com` on the proxy's direct registry upstream,
or on its gateway route, for example:

```yaml
routes:
  - {prefix: registry_, server: registry, registry: registry.example.com}
```

This is trusted attribution for this logical upstream, not a value inferred
from its MCP URL or another server's results. An unqualified result repository
without that setting does not map. Registry ports are preserved; implicit
Docker Hub names and its standard host aliases use `docker.io`, with `library/`
for single-component repositories.

Set this before the first Connections-store seed. Existing stored upstreams
and routes take precedence over YAML. The current viewer has no registry field,
and saving its gateway route editor drops route-level registry attribution;
that UI limitation is not fixed by this mapping change. A direct upstream's
seeded registry field is retained when its other connection settings change.
Use `command:` instead of `url:` for stdio. The homelab upstream is already
deployed; this repository does not deploy it.
