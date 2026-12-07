"""Locate the bundled replay resources: config, mappings and fixtures.

The wheel ships ``proxy.yaml``, ``mappings/`` and ``fixtures/`` under the
package's ``_resources/`` directory (hatchling ``force-include``), so an
installed ``karto demo`` runs from any directory with no checkout. In a source
checkout the same files live at the repository root and are used instead.
"""

from __future__ import annotations

import hashlib
import os
from importlib.resources import files
from pathlib import Path

_PACKAGE = "karto"


def bundled_replay_dir() -> Path | None:
    """The packaged ``_resources`` directory, or None outside a built wheel."""
    try:
        root = files(_PACKAGE).joinpath("_resources")
        if root.joinpath("proxy.yaml").is_file():
            return Path(str(root))
    except (FileNotFoundError, ModuleNotFoundError, TypeError, NotADirectoryError):
        pass
    return None


def checkout_replay_dir() -> Path | None:
    """The repository root when running from a source checkout, else None."""
    root = Path(__file__).resolve().parents[2]
    if (root / "proxy.yaml").is_file() and (root / "mappings").is_dir():
        return root
    return None


def resolve_replay_config(explicit: str | Path | None = None) -> tuple[Path, bool]:
    """Return ``(config_path, is_bundled)`` for the demo/serve default config.

    An explicit ``--config`` always wins. Otherwise a ``proxy.yaml`` in the
    working directory or the source checkout is used; failing that, the
    packaged replay config. ``is_bundled`` tells the caller to write evidence
    to a writable user location instead of the (read-only) package directory.
    """
    if explicit is not None:
        return Path(explicit), False
    cwd = Path("proxy.yaml")
    if cwd.is_file():
        return cwd.resolve(), False
    checkout = checkout_replay_dir()
    if checkout is not None:
        return checkout / "proxy.yaml", False
    bundled = bundled_replay_dir()
    if bundled is not None:
        return bundled / "proxy.yaml", True
    raise FileNotFoundError(
        "no proxy.yaml in the working directory or a source checkout, and no "
        "bundled replay resources are installed"
    )


def user_evidence_root() -> Path:
    """A writable per-user evidence root for the installed (no-checkout) demo.

    Resolved once here: the bundle's containment walk refuses symlinked path
    components, so every caller must get a fully real path.
    """
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return (Path(base) / "karto" / "evidence").resolve()


def replay_fixtures_dir() -> Path:
    """Fixtures directory: explicit env override, then bundled, then checkout."""
    override = os.environ.get("KARTO_FIXTURES_DIR")
    if override:
        return Path(override)
    bundled = bundled_replay_dir()
    if bundled is not None:
        return bundled / "fixtures"
    checkout = checkout_replay_dir()
    if checkout is not None:
        return checkout / "fixtures"
    return Path(__file__).resolve().parents[2] / "fixtures"

def user_data_dir() -> Path:
    """The Connections store directory: ``KARTO_DATA_DIR``, else
    ``$XDG_DATA_HOME/karto/data`` (``/app/data`` in the Docker image)."""
    override = os.environ.get("KARTO_DATA_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "karto" / "data"


def config_identity(config_path: str | Path, *, bundled: bool = False) -> str:
    """Stable identifier for the config file that seeded a Connections store."""
    if bundled:
        return "bundled"
    return str(Path(config_path).resolve())


def store_data_dir(
    config_path: str | Path,
    *,
    bundled: bool = False,
    explicit_data_dir: str | Path | None = None,
) -> tuple[Path, bool]:
    """Return ``(data_dir, is_per_config)`` for ``karto.db``.

    Explicit ``--data-dir`` and ``KARTO_DATA_DIR`` keep a flat ``<dir>/karto.db``
    layout (used by Docker Compose and targeted migrations). Otherwise each
    config file gets its own store directory under ``<user_data_dir>/stores/``.
    """
    if explicit_data_dir is not None:
        return Path(explicit_data_dir), False
    if os.environ.get("KARTO_DATA_DIR"):
        return user_data_dir(), False
    stores_root = user_data_dir() / "stores"
    if bundled:
        return stores_root / "bundled", True
    digest = hashlib.sha256(config_identity(config_path).encode("utf-8")).hexdigest()[:16]
    return stores_root / digest, True


def resolve_scope_rules() -> Path:
    """Locate ``scope-rules.yaml`` from the checkout or packaged wheel resources."""
    checkout = checkout_replay_dir()
    if checkout is not None:
        candidate = checkout / "examples" / "scoped-gateway" / "scope-rules.yaml"
        if candidate.is_file():
            return candidate
    bundled = bundled_replay_dir()
    if bundled is not None:
        candidate = bundled / "scope-rules.yaml"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "scope-rules.yaml not found in checkout or bundled replay resources"
    )
