# Manage connections and credentials

`karto serve` stores its upstream servers in a local database, `karto.db`. You manage them on the viewer's **Connections** page at <http://127.0.0.1:8765/#connections>.

## Where settings come from

On the first start, `karto serve` copies the upstreams from `proxy.yaml` into `karto.db` and records which config seeded it. After that, `karto.db` takes precedence for upstreams, gateway routes and the connection mode. Every other setting is still read from `proxy.yaml`.

- Each config file gets its own store, so the bundled demo and different `proxy.yaml` files do not share servers or tokens.
- If two different config files are pointed at the same `--data-dir`, `karto serve` refuses to start.
- If the same config file's upstreams change in YAML after seeding, `karto serve` still uses the store and prints a warning to `stderr`, in the agent's MCP startup instructions, and on the Connections page.

To start again from `proxy.yaml`, delete that config's `karto.db`.

Karto keeps `karto.db` in the first of these locations that is set:

1. `--data-dir` (`<dir>/karto.db`)
2. `$KARTO_DATA_DIR` (`<dir>/karto.db`)
3. `$XDG_DATA_HOME/karto/data/stores/<hash>/karto.db` (or `.../stores/bundled/karto.db` for the bundled demo)
4. `~/.local/share/karto/data/stores/<hash>/karto.db` (or `.../stores/bundled/karto.db` for the bundled demo)

The Docker image uses `/app/data`. Every store directory gets mode `0700` and every `karto.db` gets mode `0600`.

## Change a connection

1. On the Connections page, edit the server and click **Save**.
2. Click **Test**. Karto lists the server's tools once, with a 5-second timeout. It sorts them into `read`, `write-refused` and `unreviewed`. It doesn't call any tool and doesn't change the graph.
3. Click **Apply & restart session**.

Apply checks the new config before it changes anything. If the check fails, the page shows `apply failed, session unchanged`. If it passes, Karto waits up to 10 seconds for running calls, saves the join statistics, and starts a new session with an empty graph.

After Apply, reconnect your MCP client or list its tools again. The client isn't told that the tool list changed.

## Switch between direct servers and a gateway

Pick **Direct servers** or **Gateway** at the top of the page. Karto saves the choice at once and uses it after **Apply & restart session**.

To route gateway tools, assign each detected prefix or exact tool name to a mapped server. Then click **Save**, **Test** and **Apply & restart session**. See [Put Karto behind agentgateway](behind-agentgateway.md).

## Enable reads on an unmapped server

Karto refuses every tool on a server that has no mapping file. To allow its reads:

1. Click **Test** on the server.
2. Tick each read tool. A tool without `readOnlyHint: true` needs a second confirmation box.
3. Click **Save reviewed reads**. Karto writes `<mappings dir>/<name>.yaml`. It never overwrites an existing file.
4. Click **Apply & restart session**.

To turn those reads into graph records, follow [Map a new MCP server](map-a-new-server.md).

## How Karto handles credentials

Karto treats these headers as credentials:

- `Authorization`, `Proxy-Authorization` and `Cookie`
- any header whose name contains `token`, `key`, `secret`, `password`, `auth` or `credential`, in any case
- every custom header or bearer token that you enter on the Connections page

Rules for credentials in `proxy.yaml`:

- Take the secret from an environment variable, such as `Bearer ${TOKEN}`. Karto refuses a literal secret at startup.
- Karto refuses `user:password@` in a URL.
- Every credential must be at least 8 characters, including a decoded `Basic` password.

Karto replaces each registered credential with `[REDACTED]` in the graph, the evidence ledger and its logs. It also catches the escaped, URL-encoded, base64 and decoded `Basic` forms. Log reads pass through the same redaction before the agent sees them.

Each run's `calls.jsonl` records which connection served each call, and a 12-character HMAC fingerprint of its credential. The fingerprint key is `credential-fingerprint.key` next to `karto.db`. To list the fingerprints:

```sh
karto audit credentials
```

## Encrypt stored tokens

Tokens that you enter on the Connections page are stored in `karto.db`. To encrypt them with AES-256-GCM, set one of these variables before you start Karto:

- `KARTO_DB_KEY`: a 32-byte key, as base64 or as 64 hex characters
- `KARTO_DB_KEY_FILE`: a file that holds the key, such as a mounted Kubernetes Secret

To encrypt tokens that were stored before you set the key:

```sh
karto config encrypt-secrets --config /path/to/proxy.yaml
# or target a flat store directory directly:
karto config encrypt-secrets --data-dir /path/to/data
```

In Docker, pass the key at run time. Never build it into an image:

```sh
export KARTO_DB_KEY="$(openssl rand -base64 32)"
docker compose up
```

Or mount the key as a file:

```sh
docker run --rm -p 127.0.0.1:8000:8000 -p 127.0.0.1:8765:8765 \
  -v karto-data:/app/data -v /path/to/db.key:/run/secrets/karto-db.key:ro \
  -e KARTO_DB_KEY_FILE=/run/secrets/karto-db.key \
  karto:dev serve --http --host 0.0.0.0 --viewer-host 0.0.0.0
```

## Protect the Connections page

Only seven write routes change state. Each one checks the `Host` and `Origin` headers. If you start the viewer on a non-loopback address with `--viewer-host`, every write also needs the admin token that `karto serve` prints once at startup.
