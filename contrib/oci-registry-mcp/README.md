# Read-only OCI registry MCP server

This MCP server reads image tags and manifests from an OCI registry, such as Zot or any registry with the OCI Distribution API. With it, Karto can resolve an image tag to its manifest digest, and link that digest to the commit the image was built from. Karto doesn't bundle or deploy the server. You run it yourself and add its address to Karto.

## Why a separate server

We tried [StacklokLabs/ocireg-mcp](https://github.com/StacklokLabs/ocireg-mcp) v0.3.1 first. It reads registries correctly, but its results can't feed Karto's graph:

- `get_image_config` is the only tool that returns the `org.opencontainers.image.*` labels. Its result has no repository, tag or digest, so Karto can't key a record from it.
- `get_image_info` returns the digest of the config blob, not the manifest digest that Kubernetes records as `imageID`. Its result has no repository or tag either.
- `list_tags` returns bare tag strings, without the repository or the digest.

This server reads the same API in about 200 lines and returns records that carry their own identity.

## Run it

From a checkout:

```sh
uv sync
OCI_REGISTRY_URL=https://registry.example.com \
  OCI_USERNAME=reader OCI_PASSWORD=... \
  uv run python contrib/oci-registry-mcp/server.py --stdio
```

Or over HTTP, at `/mcp`:

```sh
OCI_REGISTRY_URL=https://registry.example.com MCP_OCI_REGISTRY_SERVER_TOKEN="$TOKEN" \
  uv run python contrib/oci-registry-mcp/server.py --http --host 127.0.0.1 --port 8084
```

Without a token, the HTTP server accepts any caller that can reach it. Keep it on loopback, or put it behind a trusted reverse proxy or a network policy. Stdio has no `Authorization` header, so the server refuses to start in stdio mode while `MCP_OCI_REGISTRY_SERVER_TOKEN` is set.

## Configuration

| Environment variable | Meaning |
| --- | --- |
| `OCI_REGISTRY_URL` | Required. The registry base URL, such as `https://registry.example.com`. |
| `OCI_USERNAME` | Optional. The registry user for basic auth. |
| `OCI_PASSWORD` | Optional. The password for that user. |
| `OCI_CA_FILE` | Optional. A PEM CA bundle for the registry's TLS certificate. |
| `MCP_OCI_REGISTRY_SERVER_TOKEN` | Optional. When set, an HTTP request without this exact bearer token gets 401. |

## Tools

Both tools are marked `readOnlyHint: true`. They send only `GET` requests, to `/v2/<repository>/tags/list`, `/v2/<repository>/manifests/<tag>` and `/v2/<repository>/blobs/<config digest>`.

- **`list_image_tags(repository, limit)`** returns sorted `{repository, tag}` records. `limit` defaults to 100, and 1,000 is the most. When more tags exist, the last record is a note that the list was cut off.
- **`get_image_info(repository, tag)`** returns one record with these fields:
  - `repository` and `tag`
  - `digest`: the manifest digest, the same value that Kubernetes records as `imageID`
  - `media_type`: the manifest's media type
  - `created`: the image's creation time, in UTC to the second
  - `labels`: only `org.opencontainers.image.revision` and `org.opencontainers.image.source`, when the image sets them

  No other part of the image config leaves the server. The server refuses a multi-architecture index or an artifact manifest.

## Limits

- The server checks repository names and tags against the OCI reference grammar before it builds a URL. Error messages never repeat them.
- It refuses registry responses larger than 8 MiB.
- A digest from the registry must look like `sha256:<64 hex characters>` before the server uses it in a URL.
- When a redirect goes to another origin, the server drops the credentials. It refuses a redirect from HTTPS to HTTP.

## Connect it to Karto

Set `registry` on the upstream to the registry's host. Karto trusts this value. It never guesses the registry from the server's URL or from another server's results.

```yaml
upstreams:
  registry:
    prefix: registry
    url: "http://127.0.0.1:8084/mcp"
    registry: registry.example.com
    headers:
      Authorization: "Bearer ${MCP_OCI_REGISTRY_SERVER_TOKEN}"
```

Behind agentgateway, set `registry` on the route instead:

```yaml
routes:
  - {prefix: registry_, server: registry, registry: registry.example.com}
```

Set it before the first `karto serve`. Karto copies upstreams into the Connections store once, and the store then takes precedence. The Connections page has no field for `registry` yet. Saving a gateway route in the page's route editor drops the route's `registry` value.

For stdio, use `command:` instead of `url:`.

## What Karto maps

`mappings/oci-registry.yaml` maps both tools:

- `get_image_info` creates an `ImageDigest` record, keyed by the manifest digest.
- An `ImageTag` from a pod read links to that `ImageDigest` through `RESOLVES_TO`, when repository and tag match.
- The `ImageDigest` links through `BUILT_FROM_REVISION` to the `Commit` named by its revision label. This works without the convention that the image tag equals the commit SHA.

Karto links a revision label only to a commit that a GitHub read already returned, and only when the label is that commit's full SHA. The label is the image builder's claim. Neither the registry nor Karto verifies it, and a base image can pass its own label on.

Karto keeps registry ports. Docker Hub names without a registry become `docker.io`, with `library/` for one-part repository names. A result repository without a registry doesn't map unless the upstream sets `registry`. `ImageDigest` records are context only in `fix_scope`: a fix never targets them.
