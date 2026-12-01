# Mappings

**How does Karto know which fields to turn into graph records and links?**

One regular YAML file per upstream server (under `mappings/`) lists reviewed read tools, which JSON/YAML paths become node keys and properties, and which exact-match join rules connect records across servers.

## Mapping format

A mapping file defines the server name, optional custom `types:`, tool extractors under `tools:`, and cross-server `joins:`:

```yaml
server: kubernetes
tools:
  pods_list:
    source: text
    each: "$[*]"
    node: Pod
    key: [metadata.namespace, metadata.name]
    props:
      name: metadata.name
      namespace: metadata.namespace
    time: status.startTime
    time_meaning: started_at
    edges:
      - type: RUNS_IMAGE
        to: ImageTag
        key: "spec.containers[0].image | image_ref"
        props:
          repository: "spec.containers[0].image | image_repository"
          tag: "spec.containers[0].image | tag"
joins:
  - from: ImageTag.tag
    to: Commit.sha
    normalise: [strip_v_prefix, lowercase]
```

Joins compare normalised keys strictly—there is no fuzzy matching. Custom node types can be declared in `types:` using CamelCase names that do not collide with built-in types or other mapping files, and a join can name a custom edge with `edge: SOME_TYPE`.

## Drafting a mapping with your agent

You can ask your agent to draft a mapping for a new server without sending samples to any extra model provider:

1. In the viewer's **Connections** tab, click **Test**, review and tick the server's read tools, click **Save reviewed reads**, and click **Apply**.
2. Ask the agent to run a few narrow reads so the session has redacted samples, then call `draft_mapping(server="your-server")`. Karto supplies up to five redacted samples, input schemas and the format rules.
3. The agent writes YAML and calls `draft_mapping(server="your-server", yaml_text=...)` to validate it. Invalid YAML, unreviewed tools, `Secret`-like kinds, or undefined join properties are rejected.
4. In **Connections**, press **Refresh drafts**, inspect the YAML diff and dry-run node/edge counts, and press **Approve** then **Apply & restart session**.

## Limits and what it costs

- **No symlinks.** Mapping files must be regular files; symlinks are refused at startup, Apply and draft approval.
- **Humans approve every change.** Pending drafts sit in `<data_dir>/drafts/` outside the active `mappings/` directory and never load until a person approves and applies them.
- **Exact matches only.** If an upstream server omits or reformats an identifier without a matching normalizer, no join edge is created; `unlinked-records` shows those gaps.
