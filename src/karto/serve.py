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
    config_identity,
    resolve_replay_config,
    store_data_dir,
    user_data_dir,
    user_evidence_root,
)
from .store import DB_NAME, open_store  # noqa: E402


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
    config_id = config_identity(config_path, bundled=bundled)
    settings = load_settings(config_path)
    if bundled:
        settings = replace(settings, evidence_root=user_evidence_root())
    resolved_dir, is_per_config = store_data_dir(
        config_path, bundled=bundled, explicit_data_dir=data_dir
    )
    legacy_db = user_data_dir() / DB_NAME
    legacy_exists = is_per_config and not bundled and legacy_db.is_file()
    store = open_store(resolved_dir)
    live = None
    viewer = None
    try:
        seeded = store.seed(
            settings.upstreams, settings.connection_mode, config_id=config_id
        )
        notices: list[str] = []
        if not seeded:
            drift = store.check_seed_match(
                settings.upstreams,
                settings.connection_mode,
                config_id=config_id,
                config_label="bundled demo config" if bundled else str(config_path),
            )
            if drift:
                notices.append(drift)
        elif legacy_exists:
            notices.append(
                f"A previous shared Connections store exists at {legacy_db} and was left untouched. "
                f"This config now uses {store.path}. To keep using the previous store, start with "
                f"--data-dir {legacy_db.parent} (or move {legacy_db} to {store.path})."
            )
        settings = replace(
            settings,
            upstreams=store.enabled_upstreams(),
            connection_mode=store.connection_mode,
        )
        print(
            f"Upstreams: {'seeded from ' + str(config_path) + ' into' if seeded else 'from'} "
            f"{store.path} (the Connections store wins over proxy.yaml after the "
            "first start)",
            file=sys.stderr,
            flush=True,
        )
        for msg in notices:
            print(f"Warning: {msg}", file=sys.stderr, flush=True)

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

        live = LiveSession(
            settings,
            lifespan=session_lifespan,
            data_dir=store.path.parent,
            startup_notices=tuple(notices),
        )
        connections = ConnectionsAPI(
            live=live,
            store=store,
            notice=" ".join(notices) or None,
        )

        if transport == "stdio":
            live.front.run(transport="stdio", show_banner=False)
        else:
            # Install before run so Uvicorn saves and later restores it.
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
        if live is not None:
            live.close()
        store.close()
    return 0
