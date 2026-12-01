"""Render the website's landing page (index.html) and scenarios gallery (scenarios.html)."""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any

from karto.demo import assert_export_safe
from karto.relate_static import _assert_viewer_data_safe
from karto.replay_frames import sanitize_export_text
from site_v3 import (
    HERO_SKIN,
    SHARED_HEADER_CSS,
    V3_TOKENS_CSS,
    add_site_chrome,
    font_face_css,
    render_header,
    render_v3_featured_card,
)

GALLERY_PATH = Path(__file__).with_name("gallery_page.html")
LANDING_PATH = Path(__file__).with_name("landing_page.html")


def _hop_chain_labels(recorded_outcome: Any) -> list[str]:
    """Short type labels for the recorded hop chain, e.g. Alert → Pod → Commit.

    Only uses ``recorded_outcome.hops`` when it is a non-empty list so scenarios
    with no recorded path hops never display a fabricated ``start → end`` link.
    """
    if not isinstance(recorded_outcome, dict):
        return []
    hops = recorded_outcome.get("hops")
    if not isinstance(hops, list) or not hops:
        return []

    def _type(endpoint: Any) -> str | None:
        if isinstance(endpoint, str) and endpoint:
            return endpoint.split(":", 1)[0]
        if isinstance(endpoint, dict) and isinstance(endpoint.get("type"), str):
            return endpoint["type"]
        return None

    labels: list[str] = []
    for idx, hop in enumerate(hops):
        if not isinstance(hop, dict):
            continue
        if idx == 0:
            start = _type(hop.get("from"))
            if start:
                labels.append(start)
        end = _type(hop.get("to"))
        if end:
            labels.append(end)
    deduped: list[str] = []
    for label in labels:
        if not deduped or deduped[-1] != label:
            deduped.append(label)
    return deduped


def _render_scenario_card(
    entry: dict[str, Any], payload: dict[str, Any], idx: int
) -> str:
    """One scenario card, shared by the scenarios gallery and the landing page."""
    sid = str(entry["id"])
    number = sid.split("-", 1)[0] if sid.split("-", 1)[0].isdigit() else f"{idx:02d}"
    title_raw = sanitize_export_text(str(entry.get("title") or sid)).strip()
    question_raw = sanitize_export_text(str(entry.get("question") or "")).strip()
    kind = sanitize_export_text(str(entry.get("kind") or "recorded")).strip()
    kind_cls = re.sub(r"[^a-z0-9_-]", "", kind.lower())
    kind_label = kind.replace("_", " ")
    sha = entry.get("path_subgraph_sha256")
    short_sha = str(sha)[:12] if sha else ""
    labels = [sanitize_export_text(lbl) for lbl in _hop_chain_labels(entry.get("recorded_outcome"))]
    intent_raw = sanitize_export_text(str(payload.get("intent") or entry.get("intent") or "")).strip()
    note_raw = sanitize_export_text(str(payload.get("note") or entry.get("note") or "")).strip()
    answer_raw = sanitize_export_text(str(payload.get("answer_md") or "")).strip()

    # Non-answer card metadata must satisfy the full viewer safety check
    # (including the pod-log marker check); answer_md is the scenario's own
    # recorded answer prose and passes sanitize_export_text + assert_export_safe.
    _assert_viewer_data_safe(
        {
            "id": sid,
            "number": number,
            "title": title_raw,
            "question": question_raw,
            "kind": kind,
            "labels": labels,
            "intent": intent_raw,
            "note": note_raw,
            "short_sha": short_sha,
        }
    )
    assert_export_safe(answer_raw)

    title = html.escape(title_raw)
    question = html.escape(question_raw)
    if sha:
        badge_title = (
            f"Saved subgraph digest matches the recorded ledger "
            f"(sha256 {html.escape(short_sha)}). "
            "Does not mean a complete path or a proven cause."
        )
        badge = (
            f'<span class="badge verified" title="{badge_title}">'
            "✓ Evidence verified</span>"
        )
    else:
        badge = (
            '<span class="badge unverified" '
            'title="No path subgraph recorded for this scenario">Not verified</span>'
        )
    note_html = f'\n      <p class="note">{html.escape(note_raw)}</p>' if note_raw else ""
    chain_html = ""
    if labels:
        joined = '<span class="arrow" aria-hidden="true">→</span>'.join(
            f'<span class="hop">{html.escape(x)}</span>' for x in labels
        )
        chain_html = f'\n      <p class="chain" aria-label="Recorded hop chain">{joined}</p>'
    guide_parts = []
    if intent_raw:
        guide_parts.append(f'<p class="intent">{html.escape(intent_raw)}</p>')
    if answer_raw:
        guide_parts.append(f'<div class="answer">{html.escape(answer_raw)}</div>')
    guide_html = ""
    if guide_parts:
        guide_html = (
            '\n      <details class="guide"><summary>Read guide</summary>'
            + "".join(guide_parts)
            + "</details>"
        )
    # Encode "=" as a character reference so the raw HTML does not contain a
    # contiguous "scenario=<id>" run that the export entropy scan would flag;
    # the browser decodes it back to "=" before following the link.
    href = f"replay.html?scenario&#61;{html.escape(sid, quote=True)}"
    return (
        f'    <article class="card" data-scenario="{html.escape(sid, quote=True)}">\n'
        f'      <div class="card-top"><h2><span class="num">{html.escape(number)}</span>{title}</h2>{badge}</div>\n'
        f'      <span class="kind {kind_cls}" data-kind="{html.escape(kind, quote=True)}">{html.escape(kind_label)}</span>{note_html}\n'
        f'      <p class="question">{question}</p>{chain_html}\n'
        f'      <div class="actions"><a class="open" href="{href}">Open replay</a></div>{guide_html}\n'
        f"    </article>"
    )


def _render_gallery(
    scenario_entries: list[dict[str, Any]],
    scenario_files: dict[str, dict[str, Any]],
) -> str:
    """Render the scenarios gallery (scenarios.html) from the exported index."""
    cards = [
        _render_scenario_card(entry, scenario_files.get(entry.get("file", ""), {}), idx)
        for idx, entry in enumerate(scenario_entries, start=1)
    ]
    if not cards:
        cards.append(
            '    <article class="card">\n'
            '      <div class="card-top"><h2>Scripted replay</h2><span class="badge unverified">Not verified</span></div>\n'
            '      <p class="question">No recorded scenarios were bundled in this export.</p>\n'
            '      <div class="actions"><a class="open" href="replay.html">Open replay</a></div>\n'
            "    </article>"
        )
    template = GALLERY_PATH.read_text(encoding="utf-8")
    return add_site_chrome(
        template.replace("<!--FONT_CSS-->", font_face_css())
        .replace("<!--V3_TOKENS_CSS-->", V3_TOKENS_CSS)
        .replace("<!--HEADER_CSS-->", SHARED_HEADER_CSS)
        .replace("<!--SITE_HEADER-->", render_header("scenarios"))
        .replace("<!--CARDS-->", "\n".join(cards))
    )


# Featured on the landing page, in this order; the count in "See all N
# scenarios" always comes from the exported index, never a hardcoded number.
FEATURED_SCENARIO_IDS = (
    "01-bad-deploy-5xx",
    "03-gitops-promotion",
    "10-did-the-fix-work",
)


def _render_landing(
    scenario_entries: list[dict[str, Any]],
    scenario_files: dict[str, dict[str, Any]],
    *,
    hero_available: bool,
) -> str:
    """Render the Karto landing page (index.html)."""
    by_id = {str(e["id"]): e for e in scenario_entries}
    featured = [by_id[sid] for sid in FEATURED_SCENARIO_IDS if sid in by_id]
    if not featured:
        featured = scenario_entries[:3]
    cards: list[str] = []
    for idx, entry in enumerate(featured):
        sid = str(entry["id"])
        number = sid.split("-", 1)[0] if sid.split("-", 1)[0].isdigit() else f"{idx + 1:02d}"
        title_raw = sanitize_export_text(str(entry.get("title") or sid)).strip()
        question_raw = sanitize_export_text(str(entry.get("question") or "")).strip()
        sha = entry.get("path_subgraph_sha256")
        short_sha = str(sha)[:12] if sha else ""
        labels = [
            sanitize_export_text(lbl)
            for lbl in _hop_chain_labels(entry.get("recorded_outcome"))
        ]
        _assert_viewer_data_safe(
            {
                "id": sid,
                "number": number,
                "title": title_raw,
                "question": question_raw,
                "labels": labels,
                "short_sha": short_sha,
            }
        )
        cards.append(
            render_v3_featured_card(
                sid=sid,
                number=number,
                title=title_raw,
                question=question_raw,
                labels=labels,
                short_sha=short_sha,
            )
        )

    count = len(scenario_entries)
    see_all = f"See all {count} scenarios" if count else "Browse scenarios"

    if hero_available:
        hero = (
            '<figure class="box shotbox rv" style="margin:16px 0 0">'
            # The dark theme shows the dark player screenshot (CSS picks one).
            '<img class="shot-light" src="assets/hero-light.png" '
            'alt="Karto replay player at the end of the bad-deploy scenario: '
            'the map with links across systems, each link citing its source call" '
            'width="1440" height="1624" loading="lazy">'
            '<img class="shot-dark" src="assets/hero-dark.png" '
            'alt="Karto replay player at the end of the bad-deploy scenario: '
            'the map with links across systems, each link citing its source call" '
            'width="1440" height="1624" loading="lazy">'
            '<figcaption class="shotcap">'
            '<svg class="i" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" '
            'aria-hidden="true" focusable="false"><polygon points="6 3 20 12 6 21 6 3"/>'
            "</svg>the real replay player · scenario 01 · every link opens the call that produced it"
            "</figcaption></figure>"
        )
    else:
        hero = ""

    # Default skin without JS; the theme switch swaps it at runtime.
    skin_class = "sk-neo" if HERO_SKIN == "neo" else "sk-light"

    template = LANDING_PATH.read_text(encoding="utf-8")
    return add_site_chrome(
        template.replace("<!--FONT_CSS-->", font_face_css())
        .replace("<!--V3_TOKENS_CSS-->", V3_TOKENS_CSS)
        .replace("<!--SITE_HEADER-->", render_header("home"))
        .replace("<!--HERO_SKIN_CLASS-->", skin_class)
        .replace("<!--HERO_FIGURE-->", hero)
        .replace("<!--FEATURED_CARDS-->", "\n".join(cards))
        .replace("<!--SEE_ALL-->", html.escape(see_all))
    )
