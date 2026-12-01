"""Small Kubernetes-shaped MCP server for proxy tests. Returns fixture data only."""

from fastmcp import FastMCP

mcp = FastMCP("kubernetes-stub")


@mcp.tool(annotations={"readOnlyHint": True})
def pods_list(namespace: str = "default") -> dict:
    return {
        "items": [
            {
                "metadata": {
                    "name": "checkout-7f9c",
                    "namespace": namespace,
                    "uid": "pod-checkout-7f9c",
                },
                "spec": {"containers": [{"image": "ghcr.io/example/checkout:a1b2c3d"}]},
                "started_at": "2026-11-15T10:03:00Z",
            }
        ]
    }


if __name__ == "__main__":
    mcp.run()
