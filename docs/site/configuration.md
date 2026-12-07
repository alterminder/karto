# Configuration

Karto reads its settings from `proxy.yaml`. Pass the path with `--config`. Without it, Karto looks for `proxy.yaml` in the working directory, then in the source checkout, and then uses the bundled demo config.

`karto serve` copies `upstreams` and `connection_mode` into the Connections store on the first start. After that, the store takes precedence for those two settings. See [Manage connections and credentials](connections-and-credentials.md).

The repository has two examples: `proxy.yaml` runs the demo fixtures, and `proxy.live.example.yaml` connects to live servers.

## Top-level settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `mappings` | required | The directory of mapping files, relative to `proxy.yaml`. |
| `node_cap` | `500` | The most records that one session graph holds. After that, Karto still forwards calls but adds no records. |
| `evidence_root` | `./evidence` | The directory for the evidence ledger. Each session writes to `<evidence_root>/<run_uuid>/`. |
| `query_timeout` | `2.0` | Seconds before `graph_path` or `graph_query` gives up. |
| `writes` | `deny` | `deny` keeps write tools in `tools/list` and refuses calls to them. `hide` also removes them from `tools/list`. No other value exists. |
| `repositories` | none | GitHub repositories that reads may address. See [repositories](#repositories). |
| `repository` | none | Shorthand for one `app` repository. You can't set both `repository` and `repositories`. |
| `handoff` | none | Commands that the viewer's Hand off panel offers. See [handoff](#handoff). |
| `connection_mode` | `gateway` when an upstream has `kind: gateway`, otherwise `direct` | Which upstreams Karto uses: `direct` servers or the `gateway`. |
| `upstreams` | required | The MCP servers that Karto connects to. See [upstreams](#upstreams). |

## repositories

A list of GitHub repositories. Karto refuses reads of any other repository, and refuses GitHub search tools.

| Field | Meaning |
| --- | --- |
| `name` | `owner/repo`. Matching ignores case. |
| `role` | `app` for the repository that fix proposals may target, at most one. `config` for a GitOps repository that Karto reads as evidence only. |

`fix_scope` needs an `app` repository.

## handoff

```yaml
handoff:
  targets:
    - name: Fixer agent
      command: "submit.sh {repo} from_spec {brief}"
```

| Field | Meaning |
| --- | --- |
| `targets[].name` | The button label in the Hand off panel. |
| `targets[].command` | The command that the panel shows and copies. Karto never runs it. `{repo}` and `{brief}` must be whole words. Other words may use only letters, digits and `_ @ % + = : , . / -`. Karto quotes the filled-in values. |

## upstreams

Each key under `upstreams` names one MCP server. Karto applies the mapping file whose `server` has the same name. Karto refuses every tool of a server that has no mapping file, until you review its reads on the Connections page.

| Field | Meaning |
| --- | --- |
| `command` | A stdio server that Karto starts, as a list of strings. Set exactly one of `command` and `url`. |
| `url` | A Streamable HTTP server that Karto connects to. |
| `prefix` | Must equal the upstream name. Tools appear to the agent as `<name>_<tool>`. |
| `env` | Names of environment variables that Karto passes to a `command` server. |
| `headers` | HTTP headers for a `url` server. Credential headers must use `${ENV_VAR}`. |
| `optional` | `true` turns the upstream off when an environment variable in its headers is unset. Default `false`. |
| `registry` | For an OCI registry server: the registry host, such as `registry.example.com`. |
| `kind` | `direct` (default) or `gateway`. |
| `routes` | For a gateway: which server's mapping applies to which tools. |

### Gateway routes

```yaml
routes:
  - {prefix: kubernetes_, server: kubernetes}
  - {names: [list_alerts], server: grafana}
```

Each route has `server` and exactly one of these:

- `prefix`: tools whose names start with this text. Karto removes the prefix.
- `names`: exact tool names. Karto keeps them unchanged.

Prefixes and names must not overlap. A route for an OCI registry server can also set `registry`. A gateway can have at most 200 routes.

## Credential rules

Karto treats `Authorization`, `Proxy-Authorization`, `Cookie` and any header whose name contains `token`, `key`, `secret`, `password`, `auth` or `credential` as a credential. A credential header must take its secret from an environment variable, such as `"Bearer ${TOKEN}"`, and the secret must be at least 8 characters. Karto refuses a literal secret, and a URL with `user:password@`, at startup.

## Environment variables

| Variable | Meaning |
| --- | --- |
| `KARTO_DATA_DIR` | A flat directory for `karto.db` and drafts. Without it or `--data-dir`, each config gets its own directory under `$XDG_DATA_HOME/karto/data/stores/<hash>` (or `stores/bundled`), falling back to `~/.local/share/karto/data/stores/`. |
| `KARTO_DB_KEY` | A 32-byte key, as base64 or 64 hex characters, that encrypts stored tokens. |
| `KARTO_DB_KEY_FILE` | A file that holds that key. |
| `AGENTGATEWAY_BINARY` | An agentgateway binary for `karto demo --fixer`, instead of the download. |
