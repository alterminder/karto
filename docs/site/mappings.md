# Mappings

A mapping file describes one MCP server. It tells Karto which tools it may call as reads and which fields of their results become graph records. It also says how those records link to records from other servers. Each server has one file, `mappings/<server>.yaml`. To create one with your agent, follow [Map a new MCP server](map-a-new-server.md).

## Example

```yaml
server: kubernetes
read_tools: [pods_list, pods_get]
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

## Top-level keys

| Key | Required | Meaning |
| --- | --- | --- |
| `server` | yes | The upstream name in `proxy.yaml`. |
| `read_tools` | no | Tools that Karto allows as reads, even without `readOnlyHint: true`. |
| `write_tools` | no | Tools that Karto always refuses, even with `readOnlyHint: true`. |
| `types` | no | Custom record types. See [Custom types](#custom-types). |
| `tools` | no | One extractor per tool. See [Tool extractors](#tool-extractors). |
| `joins` | no | Rules that link records across tool calls. See [Joins](#joins). |

## Tool extractors

Each key under `tools` is a tool name, and its value describes the records that one call produces.

| Key | Default | Meaning |
| --- | --- | --- |
| `source` | `structured` | `structured` reads the result's JSON. `text` parses the text content as JSON or YAML. |
| `each` | `$` | A path to the list of items. Karto makes one record per item. |
| `node` | | The record type: a built-in type or a custom type. |
| `key` | | One path, or a list of paths joined with `/`. The key identifies the record. |
| `props` | | Properties to store, as `name: path`. |
| `root_props` | | Properties read from the whole result, not from each item. |
| `time` | | A path to the record's source time. |
| `time_meaning` | | What the time means, such as `started_at` or `merged_at`. |
| `edges` | | Links from this record to records of another type. |
| `when` | | A filter, as `field: value`. Karto maps only the items that match. |

Each entry in `edges` has `type`, `to` (the target record type), `key` and optional `props` and `time`.

A path starts at the item and uses `.field`, `["field"]` and `[0]` or `[*]`. To transform a value, add `| transform` after the path, such as `"spec.containers[0].image | tag"`.

## Joins

A join links two records from different tool calls when their values match exactly after normalisation.

| Key | Meaning |
| --- | --- |
| `from` | The first side, as `Type.property`. |
| `to` | The second side, as `Type.property`. |
| `normalise` | Transforms that Karto applies to both sides before it compares them. |
| `edge` | Optional. A name for the link, in `UPPER_CASE`. Built-in pairs have a default name. |

Karto never matches values that are only similar. When no rule matches, the records stay unlinked, and the `unlinked-records` view lists them.

## Transforms

These transforms work in `normalise` and after `|` in a path:

| Transform | Result |
| --- | --- |
| `lowercase` | The value in lower case. |
| `strip` | The value without surrounding whitespace. |
| `strip_v_prefix` | The value without a leading `v`, so `v1.2` becomes `1.2`. |
| `tag` | The text after the last `:`, so `ghcr.io/demo/shop:1c1c15b` becomes `1c1c15b`. |
| `image_repository` | The full repository of an image reference. Karto adds `docker.io/library/` when the reference has no registry. |
| `image_ref` | The full repository and tag together, such as `docker.io/library/nginx:1.27`. |
| `repo_slug` | The lower-case `owner/repo` of a GitHub URL. |
| `pr_number` | The pull request number from the first line of a merge or squash commit message. |
| `colon_to_slash` | The value with each `:` replaced by `/`. |

`registry_repository` and `registry_image_ref` work only in paths of OCI registry mappings. They combine an image with the `registry` host from `proxy.yaml`.

## Record types

Built-in record types: `Alert`, `Application`, `Commit`, `Event`, `Flow`, `Freight`, `ImageTag`, `Pod`, `Policy`, `PullRequest` and `Stage`.

Built-in link types: `AUTHORIZED_FOR`, `BUILT_FROM`, `DEPLOYS`, `EVENT_ON`, `FIRED_ON`, `HAS_FREIGHT`, `MERGED_VIA`, `PROMOTES_IMAGE`, `RUNS_IMAGE` and `SYNCED_FROM`.

### Custom types

Declare a new record type under `types`, with its `key` fields and an optional `label` and `time_meaning`. The name must use CamelCase, or 2 to 5 capital letters such as `PVC`. It must not match a built-in type or a type from another mapping file. Custom types are context only in `fix_scope`: a fix never targets them.

## Rules that Karto enforces

- Mapping files must be regular files. Karto refuses symbolic links at startup, at Apply and when you approve a draft.
- Karto never maps a Kubernetes `Secret`, whatever the mapping says.
- Drafts live in `<data dir>/drafts/`, outside `mappings/`. A draft never loads until you approve it and apply it.
