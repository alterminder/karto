from __future__ import annotations

import functools
import html
import importlib.metadata as importlib_metadata
import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

import relate

from .handoff import evidence_state
from .replay_frames import DigestDriftError, _locate_evidence_dir
from .resources import replay_fixtures_dir

_UPSTREAM_REPO = "https://github.com/neo4j/python-graph-visualization"
_COPYRIGHT_HOLDER = "Neo4j Sweden AB"
# Fixed GPL-3.0 section 5(a) modification date (not build time, so exports stay
# byte-deterministic). Update whenever the runtime modifications below change.
_RUNTIME_MODIFIED_DATE = "2026-11-24"
_RUNTIME_MODIFICATION_NOTICE = (
    f"Modified by karto export-static on {_RUNTIME_MODIFIED_DATE}: "
    "extracted standalone module script, wrapped in an IIFE for classic deferred loading "
    "(including file://), replaced import.meta.url with document.currentScript.src, "
    "and normalized DOM IDs (neo4j-viz-data / neo4j-viz-root)."
)

_STATIC_POD_LOG_MARKERS = (
    "sk_test_payments_fake_secret_0123456789",
    "POST /checkout 500 TypeError in round_tax",
    "TypeError in round_tax",
    "starting server listen=:8080",
    "MemoryError",
    "unbounded invoice cache",
    "settlement batch #4821",
    "replaying pending settlement queue",
    "settlement batch #4820",
    "loaded settlement queue",
    "out of memory allocating settlement buffer",
)


@functools.lru_cache(maxsize=1)
def _pod_log_markers() -> tuple[str, ...]:
    markers: list[str] = list(_STATIC_POD_LOG_MARKERS)
    fixtures = replay_fixtures_dir()
    for pattern in ("pods_log*.json", "query_loki*.json"):
        for path in sorted(fixtures.rglob(pattern)):
            raw = json.loads(path.read_text(encoding="utf-8"))
            entries = raw if isinstance(raw, list) else raw.get("content", raw.get("data", []))
            for item in entries:
                if not isinstance(item, dict):
                    continue
                for key in ("text", "line", "pattern"):
                    text = item.get(key)
                    if isinstance(text, str):
                        markers.extend(
                            line.strip() for line in text.splitlines() if len(line.strip()) >= 20
                        )
    return tuple(dict.fromkeys(markers))


def _assert_viewer_data_safe(value: Any) -> None:
    from .demo import assert_export_safe

    assert_export_safe(value)
    markers = _pod_log_markers()

    def scan(item: Any) -> None:
        if isinstance(item, dict):
            for child in item.values():
                scan(child)
        elif isinstance(item, list):
            for child in item:
                scan(child)
        elif isinstance(item, str):
            assert not any(marker in item for marker in markers), "pod-log text"

    scan(value)


def _replace_once(text: str, old: str, new: str, *, label: str) -> str:
    if text.count(old) != 1:
        raise ValueError(f"unsupported neo4j-viz standalone template ({label})")
    return text.replace(old, new, 1)


def _confine_path(path: Path, root: Path, *, label: str) -> Path:
    """Resolve ``path`` strictly and refuse anything outside ``root``."""
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise DigestDriftError(f"{label}: missing or unreadable path") from exc
    if not resolved.is_relative_to(root):
        raise DigestDriftError(f"{label}: path escapes scenario directory")
    return resolved


@functools.lru_cache(maxsize=1)
def _neo4j_viz_license_bundle() -> tuple[str, bytes, bytes]:
    """Return ``(version, license_bytes, third_party_md_bytes)`` from the installed wheel."""
    dist = importlib_metadata.distribution("neo4j-viz")
    version = dist.version
    license_expression = dist.metadata.get("License-Expression") or "GPL-3.0-only"

    license_candidates = [
        f
        for f in (dist.files or ())
        if f.name == "LICENSE" and ("licenses" in f.parts or f.parts[0].endswith(".dist-info"))
    ]
    if not license_candidates:
        raise FileNotFoundError("installed neo4j-viz distribution is missing its LICENSE file")
    license_path = Path(dist.locate_file(license_candidates[0]))
    if not license_path.is_file():
        raise FileNotFoundError(f"neo4j-viz LICENSE file not found at {license_path}")
    license_bytes = license_path.read_bytes()

    tag = f"v{version}"
    third_party_md = (
        "# Third-Party Software Notice — Relate Graph Viewer Runtime\n\n"
        "The standalone graph viewer pages (`scenarios/<id>/relate-viewer.html`) and their\n"
        "shared browser runtime (`relate-viewer.js`, `relate-viewer.css`) bundle the\n"
        "browser applet from `neo4j-viz`. They are distributed as separate files opened in\n"
        "their own browser tab and are not inlined into the Apache-2.0 static replay site\n"
        "(`index.html`, `replay.html`, `replay.js`, or scenario JSON files).\n\n"
        "## Component Details\n\n"
        f"- **Component:** `neo4j-viz` (browser visualization applet)\n"
        f"- **Version:** `{version}`\n"
        f"- **Copyright holder (upstream):** {_COPYRIGHT_HOLDER}\n"
        f"- **License:** `{license_expression}` (GNU General Public License, Version 3 — full text in [`LICENSE`](./LICENSE), copied verbatim from the installed `neo4j-viz=={version}` wheel)\n"
        f"- **Upstream corresponding source:** {_UPSTREAM_REPO} (tag `{tag}`, `js-applet/` directory for the browser bundle and `python-wrapper/` for the Python package)\n\n"
        "## How the Bundled Runtime Is Produced\n\n"
        f"{_RUNTIME_MODIFICATION_NOTICE}\n\n"
        f"During `karto export-static`, `relate.viz.render_html(...)` invokes `neo4j-viz=={version}`'s\n"
        "standalone HTML template (`neo4j_viz/resources/nvl_entrypoint/index.html` inside the\n"
        "installed wheel) for each digest-verified scenario graph. To avoid repeating the ~3.9 MB\n"
        "standalone runtime across every scenario page, the exporter makes the following minimal\n"
        "packaging modifications:\n\n"
        "1. Extracts the inline `<script type=\"module\" crossorigin>` and `<style rel=\"stylesheet\" crossorigin>`\n"
        "   blocks into shared `../relate-viewer.js` and `../relate-viewer.css` files referenced\n"
        "   by relative paths from each `scenarios/<id>/relate-viewer.html`.\n"
        "2. Wraps the extracted script in an IIFE loaded via `<script defer>` and replaces\n"
        "   `import.meta.url` with `document.currentScript.src` so the viewer runs offline from\n"
        "   both `http://` and `file://` URLs, and prepends a GPL-3.0 notice header comment.\n"
        "3. Preserves the upstream Neo4j GPL-3.0 license header comments in `relate-viewer.css`.\n"
        "4. Normalizes the per-render random DOM IDs (`neo4j-viz-data-<uuid>` -> `neo4j-viz-data`,\n"
        "   `neo4j-viz-<12hex>` -> `neo4j-viz-root`) for deterministic builds, sets the page\n"
        "   `<title>`, and adds a footer attribution link to this notice and `./LICENSE`.\n"
    )
    return version, license_bytes, third_party_md.encode("utf-8")


_VIEWER_FOOTER_CSS = (
    ".karto-viewer-license{"
    "position:fixed;left:50%;bottom:12px;transform:translateX(-50%);z-index:20;"
    "padding:4px 10px;border-radius:999px;font:12px/1.35 system-ui,-apple-system,sans-serif;"
    "background:rgba(255,255,255,.94);color:#1a1a18;border:1px solid rgba(26,26,24,.18);"
    "box-shadow:0 2px 8px rgba(0,0,0,.08);white-space:nowrap;"
    "}"
    ".karto-viewer-license a{color:#2d5cc0;text-decoration:underline;}"
)

_VIEWER_FOOTER_HTML = (
    '<footer class="karto-viewer-license" aria-label="Viewer license notice">'
    'Viewer: neo4j-viz (<a href="../../relate-viewer/LICENSE" target="_blank" rel="noopener">GPL-3.0</a>)'
    ' · <a href="../../relate-viewer/THIRD_PARTY.md" target="_blank" rel="noopener">source &amp; license</a>'
    "</footer>"
)


def export_relate_assets(
    scenario_dir: Path, payload: dict[str, Any], *, visualize: bool,
) -> dict[str, bytes]:
    payload["relate_viewer_available"] = visualize
    payload["relate_viewer"] = None
    payload["relate_download"] = None
    filename = payload.get("path_subgraph_file")
    if not filename:
        return {}
    if Path(filename).name != filename:
        raise DigestDriftError(f"{payload['id']}: invalid frozen evidence path")

    try:
        scen_root = Path(scenario_dir).resolve(strict=True)
    except OSError as exc:
        raise DigestDriftError(f"{payload['id']}: scenario directory missing") from exc

    raw_evidence_entry = scen_root / "evidence"
    if raw_evidence_entry.is_symlink():
        _confine_path(raw_evidence_entry, scen_root, label=f"{payload['id']}: evidence directory")

    evidence = _locate_evidence_dir(scen_root)
    if evidence is None:
        raise DigestDriftError(f"{payload['id']}: invalid frozen evidence path")
    evidence_root = _confine_path(
        evidence, scen_root, label=f"{payload['id']}: evidence directory"
    )
    if not evidence_root.is_dir():
        raise DigestDriftError(f"{payload['id']}: evidence path is not a directory")

    src_rl = _confine_path(
        evidence_root / filename, scen_root, label=f"{payload['id']}: {filename}"
    )
    if not src_rl.is_file() or not src_rl.is_relative_to(evidence_root):
        raise DigestDriftError(f"{payload['id']}: invalid frozen evidence file {filename}")

    src_answers = _confine_path(
        evidence_root / "answers.jsonl", scen_root, label=f"{payload['id']}: answers.jsonl"
    )
    if not src_answers.is_file() or not src_answers.is_relative_to(evidence_root):
        raise DigestDriftError(f"{payload['id']}: missing frozen answers ledger")

    prefix = f"scenarios/{payload['id']}"
    digest = payload["path_subgraph_sha256"]
    assets: dict[str, bytes] = {}
    with tempfile.TemporaryDirectory(prefix="karto-relate-viz-") as tmp:
        copy = Path(tmp) / "path.rl"
        shutil.copyfile(src_rl, copy)
        state, _ = evidence_state(copy, digest)
        if state != "ok":
            raise DigestDriftError(f"{payload['id']}: digest drift in frozen viewer copy")
        raw = copy.read_bytes()
        from .demo import _TOKEN_SIGNATURE, assert_export_safe

        assert not _TOKEN_SIGNATURE.search(raw.decode("latin1")), "credential signature in .rl"
        with relate.connect(str(copy), read_only=True) as db:
            rows = db.execute("MATCH (n) RETURN n").fetchall()
            edges = db.execute("MATCH (a)-[r]->(b) RETURN a, r, b").fetchall()
            _assert_viewer_data_safe(
                [dict(row["n"].properties) for row in rows]
                + [dict(row["r"].properties) for row in edges]
            )
            if visualize:
                from relate.viz import render_html, to_visualization_graph

                version, license_bytes, third_party_bytes = _neo4j_viz_license_bundle()
                viz_rows = edges or [
                    row for row in rows if "LedgerMeta" not in (row["n"].labels or ())
                ]
                vg = to_visualization_graph(viz_rows)
                page = re.sub(r"<!--.*?-->", "", render_html(vg, height="100vh").data, flags=re.S)
                page = re.sub(r"neo4j-viz-data-[a-f0-9-]+", "neo4j-viz-data", page)
                page = re.sub(r"neo4j-viz-[a-f0-9]{12}", "neo4j-viz-root", page)
                script = re.search(r'<script type="module" crossorigin>(.*?)</script>', page, re.S)
                styles = list(re.finditer(r"<style[^>]*>(.*?)</style>", page, re.S))
                if script is None or len(styles) != 2:
                    raise ValueError("unsupported neo4j-viz standalone template")
                data_match = re.search(
                    r'<script type="application/json"[^>]*>(.*?)</script>', page, re.S
                )
                if data_match is None:
                    raise ValueError("missing Relate viewer data")
                data = json.loads(data_match[1])
                _assert_viewer_data_safe(data)
                safe_json = (
                    json.dumps(data, sort_keys=True)
                    .replace("<", "\\u003c")
                    .replace(">", "\\u003e")
                    .replace("&", "\\u0026")
                    .replace("\u2028", "\\u2028")
                    .replace("\u2029", "\\u2029")
                )
                page = _replace_once(
                    page,
                    data_match[0],
                    f'<script type="application/json" id="neo4j-viz-data">{safe_json}</script>',
                    label="data block",
                )
                js_header = (
                    f"/*!\n"
                    f" * neo4j-viz v{version} browser visualization runtime\n"
                    f" * Copyright (c) {_COPYRIGHT_HOLDER}\n"
                    f" * License: GPL-3.0-only (full text in relate-viewer/LICENSE)\n"
                    f" * {_RUNTIME_MODIFICATION_NOTICE}\n"
                    f" * Source & modifications: relate-viewer/THIRD_PARTY.md\n"
                    f" * Upstream: {_UPSTREAM_REPO} (tag v{version}, js-applet/)\n"
                    f" */\n"
                )
                # A classic deferred script also works on file://, unlike an ES module.
                js = (
                    js_header
                    + "(function(){\n"
                    + script[1].replace("import.meta.url", "document.currentScript.src")
                    + "\n})();\n"
                )
                page = _replace_once(
                    page,
                    script[0],
                    '<script defer src="../../relate-viewer.js"></script>',
                    label="module script",
                )
                page = _replace_once(
                    page,
                    styles[-1][0],
                    '<link rel="stylesheet" href="../../relate-viewer.css">',
                    label="stylesheet",
                )
                page = _replace_once(
                    page,
                    styles[0][0],
                    f"<style>{styles[0][1]}{_VIEWER_FOOTER_CSS}</style>",
                    label="base style",
                )
                page = _replace_once(
                    page,
                    "</body>",
                    f"    {_VIEWER_FOOTER_HTML}\n  </body>",
                    label="body closing tag",
                )
                title = f"Relate viewer — {html.escape(str(payload['id']))}"
                page = re.sub(
                    r"<title>.*?</title>",
                    f"<title>{title}</title>",
                    page,
                    count=1,
                    flags=re.S,
                )
                shell = re.sub(
                    r'<script type="application/json"[^>]*>.*?</script>', "", page, flags=re.S
                )
                assert_export_safe(shell)
                assert not re.search(
                    r'<(?:script|link)[^>]+(?:src|href)\s*=\s*["\'](?:https?://|/|//)',
                    page,
                    re.IGNORECASE,
                ), "non-relative or external viewer source"
                assert "@import" not in page and "fonts.googleapis" not in page
                assets["relate-viewer.js"] = js.encode("utf-8")
                assets["relate-viewer.css"] = styles[-1][1].encode("utf-8")
                assets["relate-viewer/LICENSE"] = license_bytes
                assets["relate-viewer/THIRD_PARTY.md"] = third_party_bytes
                assets[f"{prefix}/relate-viewer.html"] = page.encode("utf-8")
                payload["relate_viewer"] = f"{prefix}/relate-viewer.html"
        assets[f"{prefix}/path.rl"] = raw

    answers_text = src_answers.read_text(encoding="utf-8")
    assert_export_safe(answers_text)
    _assert_viewer_data_safe(
        [json.loads(line) for line in answers_text.splitlines() if line.strip()]
    )
    assets[f"{prefix}/answers.jsonl"] = src_answers.read_bytes()
    payload["relate_download"] = {
        "file": f"{prefix}/path.rl",
        "filename": "path.rl",
        "sha256": digest,
        "answers": f"{prefix}/answers.jsonl",
    }
    return assets
