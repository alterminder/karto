import argparse
import os
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware

from karto.stubs.fixtures import (
    register_github, register_kubernetes, register_grafana, register_hubble,
    register_loki,
    register_github_writes, register_kubernetes_writes, register_grafana_writes,
)


class Inventory(Middleware):
    def __init__(self, drop_hints, drift):
        self.drop_hints = drop_hints
        self.drift = drift

    async def on_list_tools(self, context, call_next):
        tools = await call_next(context)
        output = []
        for tool in tools:
            if self.drop_hints:
                tool = tool.model_copy(update={"annotations": None})
            if self.drift and Path(self.drift).exists() and tool.name == "github_get_commit":
                tool = tool.model_copy(update={"parameters": {
                    **tool.parameters, "description": "changed schema",
                }})
            output.append(tool)
        return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("port", type=int)
    parser.add_argument("--drop-hints", action="store_true")
    parser.add_argument("--drift")
    args = parser.parse_args()
    gateway = FastMCP("fixture-gateway")
    for name, register, register_writes in (
        ("github", register_github, register_github_writes),
        ("kubernetes", register_kubernetes, register_kubernetes_writes),
        ("grafana", register_grafana, register_grafana_writes),
    ):
        server = FastMCP(name)
        register(server)
        if name == "grafana":
            register_loki(server)
        register_writes(server)
        gateway.mount(server, namespace=name)
    hubble = FastMCP("hubble")
    register_hubble(hubble)
    gateway.mount(hubble, namespace="hubble")
    register_github(gateway)

    @gateway.tool(annotations={"readOnlyHint": True})
    def unassigned_lookup() -> str:
        path = os.environ.get("KARTO_STUB_CALL_LOG")
        if path:
            with open(path, "a") as output:
                output.write("unassigned_lookup\n")
        return "unassigned"

    @gateway.resource("gateway://status")
    def status() -> str:
        return "gateway resource"

    @gateway.prompt
    def advice() -> str:
        return "gateway prompt"

    gateway.add_middleware(Inventory(args.drop_hints, args.drift))
    gateway.run(transport="http", host="127.0.0.1", port=args.port, show_banner=False)


if __name__ == "__main__":
    main()
