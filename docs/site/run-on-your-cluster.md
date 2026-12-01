# Run Karto against your cluster

This guide points Karto at a real Kubernetes cluster, and optionally at GitHub and Grafana. You run and manage the upstream MCP servers. Karto connects to them and never deploys them.

Every port in this guide binds to `127.0.0.1` only.

## Option A: a local cluster with Docker Compose

Use this option for `kind`, `k3d`, Docker Desktop Kubernetes or `minikube` on macOS or Windows.

1. Optional: to add GitHub, set a token and pin one repository. Without them, the graph holds only Kubernetes records.

   ```sh
   export GITHUB_PERSONAL_ACCESS_TOKEN=...
   export KARTO_REPOSITORY=owner/name
   ```

2. Start the `k8s` profile:

   ```sh
   docker compose --profile k8s up
   ```

   Add `--build` if the published image isn't available to you yet.

3. Connect your agent to `http://127.0.0.1:8000/mcp`, and open the viewer at <http://127.0.0.1:8765>.

The profile starts `kubernetes-mcp-server` v0.1.3 in read-only mode, with `list_output = "yaml"` and `Secret` reads denied. Before Karto starts, a one-time `kubeconfig-prep` step copies your kubeconfig into a volume:

- It reads `~/.kube/config` and never changes it. Set `KUBECONFIG_PATH` to read another file.
- It keeps only the current context. Set `KUBE_CONTEXT` to pick another one.
- It rewrites `127.0.0.1` and `localhost` to `host.docker.internal` and keeps TLS valid with `tls-server-name`.

### If you use minikube

Minikube's kubeconfig points at certificate files under `~/.minikube`, and the container can't read them. Flatten the context into a private temporary file first:

```sh
tmp=$(mktemp) && chmod 0600 "$tmp"
kubectl config view --context=minikube --minify --raw --flatten > "$tmp"
KUBECONFIG_PATH="$tmp" docker compose --profile k8s up
rm -f "$tmp"   # the file holds cluster credentials
```

### If your cluster uses an exec credential plugin

Karto refuses kubeconfig contexts that use an `exec` plugin, which EKS, GKE and AKS use. For those clusters, follow Option B.

### Change GitHub settings later

After the first start, change GitHub on the viewer's Connections page at <http://127.0.0.1:8765/#connections>. See [Manage connections and credentials](connections-and-credentials.md).

To start over from the Compose config, remove only the `k8s` Connections volume:

```sh
docker compose --profile k8s rm -sf proxy-k8s
docker volume ls --filter label=com.docker.compose.volume=karto-k8s-data
docker volume rm <project>_karto-k8s-data
```

Removing the volume deletes every saved `k8s` connection and token. Don't use `docker compose down -v`: it also deletes the evidence ledger.

## Option B: Karto on the host

Use this option on native Linux Docker hosts, for clusters that use an `exec` credential plugin, and for any setup without Compose.

On native Linux, a container can't reach a cluster API server that listens on the host's `127.0.0.1`. Don't expose the API server to fix that. Run everything on the host instead:

1. Run `kubernetes-mcp-server` v0.1.3 on `127.0.0.1:8081` with `read_only = true`, `list_output = "yaml"` and `Secret` denied. `compose/kubernetes-mcp-server.toml` has a matching config.
2. Copy `proxy.live.example.yaml` to `proxy.yaml` and edit the upstreams. [Configuration](configuration.md) lists every setting.
3. Start Karto:

   ```sh
   uv run karto serve --http --port 8000 --config proxy.yaml
   ```

4. Connect your agent. See [Connect Karto to your agent](connect-your-agent.md).

## Grant read-only Kubernetes access

Give the ServiceAccount of `kubernetes-mcp-server` read access to the kinds that Karto maps. Core kinds such as pods and events need the usual `get` and `list` rules. These extra rules cover metrics, certificates, volumes and logs:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: karto-observer
rules:
  - apiGroups: ["metrics.k8s.io"]     # pods_top
    resources: ["pods"]
    verbs: ["get", "list"]
  - apiGroups: ["cert-manager.io"]    # reads spec.secretName, never the Secret
    resources: ["certificates"]
    verbs: ["get", "list"]
  - apiGroups: ["longhorn.io"]
    resources: ["volumes"]
    verbs: ["get", "list"]
  - apiGroups: [""]                   # pods_log
    resources: ["pods", "pods/log"]
    verbs: ["get"]
```

To query Loki logs, the `mcp-grafana` service account needs the Viewer role and query permission on a Loki data source. The Loki credentials stay in Grafana.

## Pin your GitHub repositories

Set `repositories` in `proxy.yaml` before the first start:

```yaml
repositories:
  - name: owner/app-repo
    role: app
  - name: owner/gitops-repo
    role: config
```

- An `app` repository is one that a fix proposal may target. You can set at most one.
- A `config` repository is a GitOps repository. Karto reads it as evidence and never targets it with a fix.

Karto then refuses GitHub search tools and every repository not in the list. Only these tools pass: `pull_request_read`, `get_commit`, `get_file_contents`, `list_commits` and `list_pull_requests`.

## Add Hubble or an OCI registry

Both are optional upstreams that you run yourself:

- **Hubble** adds network flows and policy denials. A denied flow links to the `CiliumNetworkPolicy` or `NetworkPolicy` that dropped it. See `contrib/hubble-mcp/README.md`.
- **An OCI registry** resolves each image tag to its digest, and links the digest to the commit in its `org.opencontainers.image.revision` label. Set `registry: registry.example.com` on the upstream. See `contrib/oci-registry-mcp/README.md`.

## Next steps

- To keep upstream tokens out of Karto too, follow [Put Karto behind agentgateway](behind-agentgateway.md).
- To encrypt stored tokens, follow [Manage connections and credentials](connections-and-credentials.md).
