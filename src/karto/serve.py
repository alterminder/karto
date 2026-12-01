"""``karto serve``: run the proxy for one agent session.

One proxy process serves one agent session. Over HTTP the proxy does not refuse
a second client: modern MCP clients send no stable session ID, so there is
nothing reliable to refuse against. Every client of one process shares that
process's graph, mapper, ledger and run id, so a second client reads and extends
the first client's evidence. One agent per process is therefore a deployment
rule, not an enforced lock: each agent gets its own proxy process and port.
Independent MCP sessions are not isolation.

Upstreams live in the Connections store (``<data_dir>/karto.db``). On the first
start ``proxy.yaml`` seeds it; from then on the store is the only source of
truth for upstreams, and ``proxy.yaml`` keeps the other settings. Upstreams are
``command`` (stdio) or ``url`` (streamable HTTP) entries. URL upstreams may carry ``headers`` with ``${ENV_VAR}``
substitution; a missing variable is a clear startup error and header values are
never logged or stored.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("FASTMCP_LOG_LEVEL", "INFO")

from .config import load_settings  # noqa: E402
from .connections import ConnectionsAPI, LiveSession  # noqa: E402
from .resources import (  # noqa: E402
    resolve_replay_config,
    user_data_dir,
    user_evidence_root,
)
from .store import open_store  # noqa: E402


def _close_on_exit_signal(runtime, before_close=None) -> None:
    """Write the session evidence when Uvicorn re-raises the stop signal.

    FastMCP's streamable-HTTP user lifespan is not torn down on SIGTERM, so the
    session cannot be closed from there. Uvicorn instead saves the handler that
    was installed before ``run``, restores it after the ASGI shutdown and
    re-raises the captured signal. Closing here therefore runs after shutdown but
    before the process exits — the ordinary ``docker stop`` / compose path. The
    close is idempotent, so the lifespan and outer fallback may also call it.
    """

    def close_and_reraise(signum, frame):
        try:
            if before_close is not None:
                before_close()
            runtime.close()
        finally:
            signal.signal(signum, signal.SIG_DFL)
            signal.raise_signal(signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, close_and_reraise)


def run_serve(
    config: str | Path | None = None,
    *,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
    viewer_host: str = "127.0.0.1",
    viewer_port: int | None = None,
    no_viewer: bool = False,
    data_dir: str | Path | None = None,
) -> int:
    from .redact import install_log_scrubber

    install_log_scrubber()
    config_path, bundled = resolve_replay_config(config)
    settings = load_settings(config_path)
    if bundled:
        settings = replace(settings, evidence_root=user_evidence_root())
    # Upstreams: proxy.yaml seeds an empty store once; the store wins after.
    store = open_store(data_dir if data_dir is not None else user_data_dir())
    seeded = store.seed(settings.upstreams, settings.connection_mode)
    settings = replace(settings, upstreams=store.enabled_upstreams(), connection_mode=store.connection_mode)
    print(
        f"Upstreams: {'seeded from ' + str(config_path) + ' into' if seeded else 'from'} "
        f"{store.path} (the Connections store wins over proxy.yaml after the "
        "first start)",
        file=sys.stderr,
        flush=True,
    )
    live = None
    viewer = None

    @asynccontextmanager
    async def session_lifespan(server):
        nonlocal viewer
        if not no_viewer:
            from .viewer import start_viewer, viewer_url

            viewer = start_viewer(
                live.runtime,
                host=viewer_host,
                port=viewer_port,
                connections=connections,
                owner_loop=asyncio.get_running_loop(),
            )
            if viewer is not None:
                vhost, vport = viewer.address
                # stderr, never stdout: under --stdio, stdout is the MCP channel.
                print(f"Session viewer: {viewer_url(vhost, vport)}", file=sys.stderr, flush=True)
                if viewer.admin_token is not None:
                    # Printed once, here only: the page asks for it before any write.
                    print(
                        f"Connections admin token: {viewer.admin_token}",
                        file=sys.stderr,
                        flush=True,
                    )
        try:
            yield {}
        finally:
            if viewer is not None:
                viewer.stop()
                viewer.reader.detach_loop()
            if live is not None:
                live.close()

    live = LiveSession(settings, lifespan=session_lifespan, data_dir=store.path.parent)
    # Eager, not inside the viewer branch: construction registers draft_mapping
    # on the front server, and --no-viewer must keep that tool.
    connections = ConnectionsAPI(live=live, store=store)

    try:
        if transport == "stdio":
            live.front.run(transport="stdio", show_banner=False)
        else:
            # Install before run so Uvicorn saves and later restores it.
            # ``live.close`` closes whichever runtime is current at exit.
            _close_on_exit_signal(
                live, before_close=lambda: viewer.stop() if viewer is not None else None
            )
            live.front.run(
                transport="streamable-http",
                host=host,
                port=port,
                show_banner=False,
            )
    finally:
        if viewer is not None:
            viewer.stop()
        live.close()
        store.close()
    return 0
