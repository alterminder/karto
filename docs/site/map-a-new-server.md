# Map a new MCP server

Karto turns a server's tool results into graph records only when a mapping file describes them. This guide has your agent draft that file from real responses. You review and approve it. Karto never sends the samples to another model provider.

## Before you start

- The server is connected on the Connections page.
- You enabled its read tools with **Save reviewed reads**. See "Enable reads on an unmapped server" in [Manage connections and credentials](connections-and-credentials.md).

## Draft the mapping

1. Ask the agent to run a few narrow reads on the server. Karto keeps redacted samples of the responses for this session.
2. Ask the agent to call `draft_mapping(server="your-server")`. Karto returns up to five redacted samples, the tools' input schemas and the [mapping format](mappings.md).
3. The agent writes the YAML and calls `draft_mapping(server="your-server", yaml_text=...)` to check it. Karto rejects YAML that doesn't parse, uses tools that you didn't review, maps a `Secret`-like kind, or joins on a property that no tool produces.
4. The agent fixes the errors and checks again until the draft passes.

Karto saves each passing draft in `<data dir>/drafts/` with mode `0600`. A draft stays inactive until you approve it.

## Approve the mapping

1. On the Connections page, click **Refresh drafts**.
2. Read the YAML diff and the dry-run counts of records and links.
3. Click **Approve**, then **Apply & restart session**.

Karto moves the file into the `mappings/` directory and starts a new session with the mapping active.

## Check the result

Run a read on the server again, then ask the agent to call `graph_query(view="unlinked-records")`. Records that should join another server's records but appear in this list point to a join rule that doesn't match. Compare the values on both sides, and add a `normalise` transform if they differ only in format.

To lint every mapping file:

```sh
karto check-mappings
```

## Write a mapping by hand

You can also write `mappings/<server>.yaml` yourself. [Mappings](mappings.md) describes the format. Karto refuses mapping files that are symbolic links.
