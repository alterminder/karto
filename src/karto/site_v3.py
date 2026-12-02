"""The favicon and self-hosted fonts that the viewer page loads."""

from __future__ import annotations

import shutil
from pathlib import Path

# Rounded square with cut-out K graph mark (vector redraw of docs/karto.png).
_LOGO_OPTION_3_INNER = (
    '<mask id="karto-logo-m" maskUnits="userSpaceOnUse" x="0" y="0" width="32" height="32">'
    '<rect width="32" height="32" fill="#fff"/>'
    '<line x1="9.8" y1="6.5" x2="9.8" y2="25.5" stroke="#000" stroke-width="2" stroke-linecap="round"/>'
    '<line x1="9.8" y1="16" x2="23" y2="6.5" stroke="#000" stroke-width="2" stroke-linecap="round"/>'
    '<line x1="9.8" y1="16" x2="23" y2="25.5" stroke="#000" stroke-width="2" stroke-linecap="round"/>'
    '<circle cx="9.8" cy="16" r="3.9" fill="#000"/>'
    '<circle cx="9.8" cy="6.5" r="2.7" fill="#000"/>'
    '<circle cx="9.8" cy="25.5" r="2.7" fill="#000"/>'
    '<circle cx="23" cy="6.5" r="2.7" fill="#000"/>'
    '<circle cx="23" cy="25.5" r="2.7" fill="#000"/>'
    "</mask>"
    '<rect mask="url(#karto-logo-m)" x="0" y="0" width="32" height="32" rx="7" '
    'fill="var(--lg-ink, #111214)"/>'
)

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32" '
    f'style="--lg-ink:#111214">{_LOGO_OPTION_3_INNER}</svg>\n'
)

_FONT_FILES = (
    "instrument-sans-latin.woff2",
    "geist-mono-latin.woff2",
    "momo-trust-display-karto.woff2",
    "OFL-InstrumentSans.txt",
    "OFL-Geist.txt",
)


def site_fonts_dir() -> Path:
    """Return the packaged self-hosted fonts directory."""
    return Path(__file__).with_name("site_assets") / "fonts"


def copy_site_assets(out: Path) -> None:
    """Copy self-hosted font files, OFL licences, and favicon into ``out/assets/``."""
    fonts_src = site_fonts_dir()
    fonts_dst = out / "assets" / "fonts"
    fonts_dst.mkdir(parents=True, exist_ok=True)
    for name in sorted(_FONT_FILES):
        src = fonts_src / name
        if not src.is_file():
            raise FileNotFoundError(f"missing site font asset: {src}")
        shutil.copyfile(src, fonts_dst / name)
    favicon_dst = out / "assets" / "favicon.svg"
    favicon_dst.parent.mkdir(parents=True, exist_ok=True)
    favicon_dst.write_text(FAVICON_SVG, encoding="utf-8")
