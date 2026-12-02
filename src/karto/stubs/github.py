"""Small GitHub-shaped MCP server for proxy tests. Returns fixture data only."""

from fastmcp import FastMCP

mcp = FastMCP("github-stub")


@mcp.tool(annotations={"readOnlyHint": True})
def get_pull_request(number: int) -> dict:
    return {
        "number": number,
        "title": "Checkout: apply tax before discount",
        "state": "closed",
        "merged": True,
        "merge_commit_sha": "a1b2c3d",
        "merged_at": "2026-11-15T10:01:00Z",
    }


if __name__ == "__main__":
    mcp.run()
