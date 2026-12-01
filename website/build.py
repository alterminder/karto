"""Build the karto.im website around the app's static replay export.

    uv run python website/build.py --out dist/static-replay [--scenario homelab]

Runs ``karto export-static`` into ``--out``, then adds the landing page
(index.html), the scenarios gallery (scenarios.html), the try-it path picker
(try.html), the rendered docs (docs/) and the hero screenshots, and links the
replay page's header to them.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from karto.cli import main as karto_main
from karto.demo import assert_export_safe
from pages import _render_gallery, _render_landing
from site_docs import export_docs
from site_v3 import add_site_chrome

DOCS_DIR = Path(__file__).resolve().parents[1] / "docs"

# The replay page's header links only inside the app; on the website the
# wordmark goes home and the site nav follows it.
_REPLAY_WORDMARK = '<a class="wordmark" href="#session">'
_REPLAY_SITE_NAV = """
  <nav class="site-nav" aria-label="Site">
    <a href="scenarios.html">Scenarios</a>
    <a href="docs/index.html">Docs</a>
    <a href="try.html">Try it</a>
  </nav>"""
_REPLAY_SITE_NAV_CSS = """<style>
  header.site .wordmark { margin-right: 0; }
  .site-nav { display: flex; gap: 2px; margin-left: auto; }
  .site-nav a {
    padding: 7px 12px; border-radius: 999px; border: 0;
    font: 500 13px/1 var(--mono); color: var(--muted); text-decoration: none;
  }
  .site-nav a:hover { color: var(--ink); background: var(--chip); }
</style>
</head>"""


def _add_replay_site_nav(page: str) -> str:
    start = page.index(_REPLAY_WORDMARK)
    end = page.index("</a>", start) + len("</a>")
    head = page[:start].replace("</head>", _REPLAY_SITE_NAV_CSS, 1)
    wordmark = page[start:end].replace('href="#session"', 'href="index.html"', 1)
    return head + wordmark + _REPLAY_SITE_NAV + page[end:]


def build_site(out: Path, scenario: str) -> int:
    code = karto_main(["export-static", "--out", str(out), "--scenario", scenario])
    if code:
        return code

    index = json.loads((out / "scenarios" / "index.json").read_text(encoding="utf-8"))
    scenario_entries = index["scenarios"]
    scenario_files = {
        entry["file"]: json.loads((out / entry["file"]).read_text(encoding="utf-8"))
        for entry in scenario_entries
    }

    replay = out / "replay.html"
    replay_text = _add_replay_site_nav(replay.read_text(encoding="utf-8"))
    assert_export_safe(replay_text)
    replay.write_text(replay_text, encoding="utf-8")

    gallery_text = _render_gallery(scenario_entries, scenario_files)
    assert_export_safe(gallery_text)
    (out / "scenarios.html").write_text(gallery_text, encoding="utf-8")

    # Hero screenshots of the current player, exported under short names: the
    # source screenshot names are long enough to trip the export's
    # high-entropy string scan.
    site_assets: dict[str, bytes] = {}
    hero_sources = {
        "assets/hero-light.png": "replay-hero-01-1440-light.png",
        "assets/hero-dark.png": "replay-hero-01-1440-dark.png",
    }
    for rel, name in hero_sources.items():
        source = DOCS_DIR / "assets" / name
        if source.is_file():
            site_assets[rel] = source.read_bytes()
    hero_available = all(rel in site_assets for rel in hero_sources)
    for rel, content in sorted(site_assets.items()):
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    shutil.rmtree(out / "docs", ignore_errors=True)
    export_docs(out)

    landing_text = _render_landing(
        scenario_entries,
        scenario_files,
        hero_available=hero_available,
    )
    assert_export_safe(landing_text)
    (out / "index.html").write_text(landing_text, encoding="utf-8")

    try_text = add_site_chrome((DOCS_DIR / "try-it.html").read_text(encoding="utf-8"))
    assert_export_safe(try_text)
    (out / "try.html").write_text(try_text, encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the karto.im website.")
    parser.add_argument("--out", required=True, type=Path, help="output directory")
    parser.add_argument(
        "--scenario",
        choices=("synthetic", "homelab"),
        default="synthetic",
        help="scripted replay to export (default: synthetic)",
    )
    args = parser.parse_args(argv)
    return build_site(args.out, args.scenario)


if __name__ == "__main__":
    sys.exit(main())
