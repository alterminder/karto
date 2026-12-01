"""The karto.im website build (website/build.py) around the static replay export."""

from __future__ import annotations

import contextlib
import html
import io
import json
import re
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from build import main as build_main
from site_docs import DOCS_NAV
from site_v3 import THEME_BOOT_JS, THEME_SWITCH_HTML
from test_static_replay import (
    CHROME,
    ROOT,
    _review_site_server,
    _run_chrome,
    assert_internal_links_resolve,
    assert_static_site_private,
    assert_theme_switch_toggles_with_blocked_storage,
)


def _build(out: Path, *args: str) -> tuple[int, str]:
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        code = build_main(["--out", str(out), *args])
    return code, stdout.getvalue()


@pytest.fixture(scope="module")
def exported_sites(tmp_path_factory):
    """Build both the synthetic and the homelab website once for the module."""
    syn_dir = tmp_path_factory.mktemp("site-synthetic") / "site"
    hl_dir = tmp_path_factory.mktemp("site-homelab") / "site"
    syn_code, syn_out = _build(syn_dir)
    hl_code, hl_out = _build(hl_dir, "--scenario", "homelab")
    assert syn_code == 0, syn_out
    assert hl_code == 0, hl_out
    return {"synthetic": (syn_dir, syn_out), "homelab": (hl_dir, hl_out)}


def test_website_adds_pages_and_assets_around_the_replay(exported_sites):
    for scenario in ("synthetic", "homelab"):
        site_dir, stdout = exported_sites[scenario]
        assert "Static replay exported" in stdout
        for rel in (
            "index.html",
            "scenarios.html",
            "try.html",
            "replay.html",
            "replay.js",
            "graph.json",
            "scenarios/index.json",
            "assets/favicon.svg",
            "assets/hero-light.png",
            "assets/hero-dark.png",
            "assets/how-it-works.svg",
            "assets/kagent-fix-architecture.svg",
            "assets/fonts/instrument-sans-latin.woff2",
            *(f"docs/{slug}" for _section, slug, _md, _title in DOCS_NAV),
        ):
            assert (site_dir / rel).is_file(), f"{scenario}: missing {rel}"


@pytest.mark.parametrize("scenario", ["synthetic", "homelab"])
def test_website_has_no_absolute_urls_or_external_hosts_and_passes_privacy_scan(
    exported_sites, scenario
):
    site_dir, _ = exported_sites[scenario]
    assert_static_site_private(site_dir)


def test_website_all_internal_links_resolve(exported_sites):
    syn_dir, _ = exported_sites["synthetic"]
    assert_internal_links_resolve(syn_dir, min_pages=13)


def test_website_build_is_deterministic_and_cleans_reused_output_dir(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    assert _build(first)[0] == 0
    assert _build(second)[0] == 0

    def tree(root: Path) -> dict[str, bytes]:
        return {
            str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    first_tree = tree(first)
    assert first_tree == tree(second)

    # Rebuilding into a used directory removes stale docs pages.
    (second / "docs" / "stale.html").write_text("stale", encoding="utf-8")
    assert _build(second)[0] == 0
    assert tree(second) == first_tree


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_website_theme_switch_toggles_with_blocked_storage(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    assert_theme_switch_toggles_with_blocked_storage(
        syn_dir,
        ("replay.html", "index.html", "scenarios.html", "try.html", "docs/index.html"),
        tmp_path,
    )


def test_workflow_and_readme_document_static_replay():
    import yaml

    workflow_path = ROOT / ".github/workflows/static-replay.yml"
    assert workflow_path.is_file()
    raw = workflow_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    triggers = parsed.get("on") or parsed.get(True)
    assert "main" in triggers["push"]["branches"]
    steps = parsed["jobs"]["build"]["steps"]
    uses = [s.get("uses") for s in steps if s.get("uses")]
    assert uses == [
        "actions/checkout@v7.0.1",
        "astral-sh/setup-uv@v10.3.3",
        "actions/upload-artifact@v7.0.2",
    ]
    assert any("website/build.py" in (s.get("run") or "") for s in steps)
    assert "upload-pages-artifact@v5.0.0" in raw

    quickstart = (ROOT / "docs/site/quickstart.md").read_text(encoding="utf-8")
    assert "### Open the static replay" in quickstart
    assert "karto export-static --out" in quickstart
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "docs/assets/replay-hero-01-1440-light.png" in readme
    assert (ROOT / "docs/assets/replay-hero-01-1440-light.png").is_file()


def test_export_static_gallery_cards_badges_hop_chains_and_guides(exported_sites):
    from html.parser import HTMLParser
    from urllib.parse import parse_qs, urlsplit

    syn_dir, _ = exported_sites["synthetic"]
    gallery_html = (syn_dir / "scenarios.html").read_text(encoding="utf-8")
    index_data = json.loads((syn_dir / "scenarios/index.json").read_text(encoding="utf-8"))
    scenarios = index_data["scenarios"]
    assert len(scenarios) == 10

    class GalleryParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.wordmark = ""
            self.repo_hrefs: list[str] = []
            self.cards: list[dict] = []
            self._in_header = False
            self._capture: tuple[str, dict | None] | None = None
            self._card: dict | None = None

        def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
            attrs = dict(attrs_list)
            classes = set((attrs.get("class") or "").split())
            if tag == "header" and "site" in classes:
                self._in_header = True
            elif self._in_header and tag == "a" and "wordmark" in classes:
                self._capture = ("wordmark", None)
            elif self._in_header and tag == "a" and "gh" in classes:
                self.repo_hrefs.append(attrs.get("href") or "")
            elif tag == "article" and "card" in classes:
                self._card = {
                    "scenario": attrs.get("data-scenario"),
                    "num": "",
                    "title": "",
                    "badge_text": "",
                    "badge_class": "",
                    "badge_title": "",
                    "kind_attr": "",
                    "kind_text": "",
                    "note": "",
                    "question": "",
                    "hops": [],
                    "open_href": "",
                    "guide_summary": "",
                    "intent": "",
                    "answer": "",
                }
                self.cards.append(self._card)
            elif self._card is not None:
                if tag == "span" and "num" in classes:
                    self._capture = ("num", self._card)
                elif tag == "h2":
                    self._capture = ("title", self._card)
                elif tag == "span" and "badge" in classes:
                    self._card["badge_class"] = attrs.get("class") or ""
                    self._card["badge_title"] = attrs.get("title") or ""
                    self._capture = ("badge_text", self._card)
                elif tag == "span" and "kind" in classes:
                    self._card["kind_attr"] = attrs.get("data-kind") or ""
                    self._capture = ("kind_text", self._card)
                elif tag == "p" and "note" in classes:
                    self._capture = ("note", self._card)
                elif tag == "p" and "question" in classes:
                    self._capture = ("question", self._card)
                elif tag == "span" and "hop" in classes:
                    self._card["hops"].append("")
                    self._capture = ("hop", self._card)
                elif tag == "a" and "open" in classes:
                    self._card["open_href"] = attrs.get("href") or ""
                elif tag == "summary":
                    self._capture = ("guide_summary", self._card)
                elif tag == "p" and "intent" in classes:
                    self._capture = ("intent", self._card)
                elif tag == "div" and "answer" in classes:
                    self._capture = ("answer", self._card)

        def handle_endtag(self, tag: str) -> None:
            if tag == "header":
                self._in_header = False
            elif tag == "article":
                self._card = None
                self._capture = None
            elif self._capture is not None:
                key, card = self._capture
                if key == "num" and tag == "span":
                    self._capture = ("title", card)
                elif (
                    (key == "wordmark" and tag == "a")
                    or (key == "title" and tag == "h2")
                    or (key in ("badge_text", "kind_text", "hop") and tag == "span")
                    or (key in ("question", "intent", "note") and tag == "p")
                    or (key == "guide_summary" and tag == "summary")
                    or (key == "answer" and tag == "div")
                ):
                    self._capture = None

        def handle_data(self, data: str) -> None:
            if self._capture is None:
                return
            key, card = self._capture
            if key == "wordmark":
                self.wordmark += data
            elif card is not None:
                if key == "hop":
                    card["hops"][-1] += data
                else:
                    card[key] += data

    parser = GalleryParser()
    parser.feed(gallery_html)

    assert parser.wordmark.strip() == "Karto"
    assert parser.repo_hrefs == ["https://github.com/alterminder/karto"]
    assert len(parser.cards) == 10
    assert [c["scenario"] for c in parser.cards] == [s["id"] for s in scenarios]

    verified_ids: list[str] = []
    unverified_ids: list[str] = []
    for card, entry in zip(parser.cards, scenarios, strict=True):
        sid = entry["id"]
        assert card["num"].strip() == sid.split("-", 1)[0]
        assert entry["title"] in card["title"]
        assert card["question"].strip() == entry["question"].strip()
        assert card["kind_attr"] == entry["kind"]
        assert card["note"].strip() == entry["note"].strip()
        assert card["guide_summary"].strip() == "Read guide"
        assert card["intent"].strip() == entry["intent"].strip()
        assert card["answer"].strip() != ""

        # Deep-link resolves to an existing file with the right ?scenario=<id>
        parsed_link = urlsplit(card["open_href"])
        assert parsed_link.path == "replay.html"
        assert (syn_dir / parsed_link.path).is_file()
        assert parse_qs(parsed_link.query) == {"scenario": [sid]}

        # Badges reflect export's existing digest verification result
        sha = entry["path_subgraph_sha256"]
        if sha:
            verified_ids.append(sid)
            assert card["badge_text"].strip() == "✓ Evidence verified"
            assert "verified" in card["badge_class"].split()
            assert card["badge_title"] == (
                f"Saved subgraph digest matches the recorded ledger "
                f"(sha256 {sha[:12]}). "
                "Does not mean a complete path or a proven cause."
            )
        else:
            unverified_ids.append(sid)
            assert card["badge_text"].strip() == "Not verified"
            assert "unverified" in card["badge_class"].split()

    assert len(verified_ids) == 7
    assert unverified_ids == [
        "06-seen-before-bm25",
        "07-network-policy-drop",
        "09-secret-and-write-refusal",
    ]

    by_id = {c["scenario"]: c for c in parser.cards}
    noted = {c["scenario"] for c in parser.cards if c["note"].strip()}
    assert noted == {"02-oomkill-crashloop", "05-hotfix-outside-ci"}
    for sid in noted:
        assert by_id[sid]["note"].startswith("Intentional data gap:")
    # The note sits on the card front under the kind badge, before the question.
    card_02_html = gallery_html.split('data-scenario="02-oomkill-crashloop"', 1)[1].split(
        "</article>", 1
    )[0]
    assert (
        card_02_html.index('class="kind')
        < card_02_html.index('<p class="note">')
        < card_02_html.index('<p class="question">')
    )
    assert by_id["01-bad-deploy-5xx"]["hops"] == [
        "Alert",
        "Pod",
        "ImageTag",
        "Commit",
        "PullRequest",
    ]
    assert by_id["03-gitops-promotion"]["hops"] == ["Stage", "Application", "Commit"]
    # Scenario 04 has hops: [] — must not fabricate an Alert -> PullRequest chain.
    assert by_id["04-red-herring-alert"]["hops"] == []
    assert by_id["09-secret-and-write-refusal"]["hops"] == []


def test_gallery_sanitizes_html_and_rejects_pod_log_metadata():
    from pages import _render_gallery

    entry = {
        "id": "01-xss-check",
        "title": "Check <script>alert(1)</script> at /Users/alice/work",
        "question": "Did /tmp/leak happen?",
        "kind": "positive",
        "intent": "Verify escaping <b>ok</b>",
        "recorded_outcome": {
            "hops": [{"from": "Alert:a", "edge": "FIRED_ON", "to": "Pod:p"}]
        },
        "path_subgraph_sha256": "a" * 64,
        "file": "scenarios/01-xss-check.json",
    }
    rendered = _render_gallery(
        [entry],
        {
            "scenarios/01-xss-check.json": {
                "intent": entry["intent"],
                "answer_md": "Line 1 <img src=x onerror=alert(1)>\nPath /Users/alice/secret",
            }
        },
    )
    assert "<script>alert(1)</script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "&lt;img src=x onerror=alert(1)&gt;" in rendered
    assert "/Users/alice/" not in rendered
    assert "/tmp/leak" not in rendered

    bad_entry = {**entry, "intent": "Leaked TypeError in round_tax from logs"}
    with pytest.raises(AssertionError, match="pod-log text"):
        _render_gallery([bad_entry], {"scenarios/01-xss-check.json": {"answer_md": "ok"}})


def test_gallery_note_escaped_sanitized_and_absent_without_note():
    from pages import _render_gallery

    entry = {
        "id": "02-gap-check",
        "title": "Gap check",
        "question": "Where does the chain stop?",
        "kind": "partial",
        "note": "Intentional data gap: commit 40c4770 <b>missing</b> at /Users/alice/work",
        "recorded_outcome": {
            "hops": [{"from": "Pod:p", "edge": "RUNS_IMAGE", "to": "ImageTag:i"}]
        },
        "file": "scenarios/02-gap-check.json",
    }
    rendered = _render_gallery([entry], {"scenarios/02-gap-check.json": {}})
    assert '<p class="note">' in rendered
    assert "&lt;b&gt;missing&lt;/b&gt;" in rendered
    assert "<b>missing</b>" not in rendered
    assert "/Users/alice/" not in rendered

    without_note = {k: v for k, v in entry.items() if k != "note"}
    rendered_without = _render_gallery([without_note], {"scenarios/02-gap-check.json": {}})
    assert 'class="note"' not in rendered_without

    bad_entry = {**entry, "note": "Leaked TypeError in round_tax from logs"}
    with pytest.raises(AssertionError, match="pod-log text"):
        _render_gallery([bad_entry], {"scenarios/02-gap-check.json": {}})


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_gallery_responsive_theme_and_deep_link_in_browser(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    target_id = "03-gitops-promotion"

    gallery_driver = r"""
      (async () => {
        try {
          const cards = [...document.querySelectorAll('article.card')];
          const verified = cards.filter(c => c.querySelector('.badge.verified')).length;
          const unverified = cards.filter(c => c.querySelector('.badge.unverified')).length;
          const overflowLight = document.documentElement.scrollWidth > window.innerWidth;
          const themeAttr = document.documentElement.getAttribute('data-theme');
          // The three-way theme switch sits in the footer; no player toggle.
          const noToggle = !document.getElementById('toggle-theme')
            && !!document.querySelector('footer.sitefoot [role="radiogroup"]');
          const firstDetails = cards[0].querySelector('details.guide');
          firstDetails.open = true;
          const guideOpen = firstDetails.open && firstDetails.querySelector('.answer').textContent.trim().length > 0;
          const targetHref = document.querySelector('article.card[data-scenario="03-gitops-promotion"] a.open').getAttribute('href');
          const visibleIds = () => [...document.querySelectorAll('article.card[data-scenario]')]
            .filter(c => getComputedStyle(c).display !== 'none').map(c => c.dataset.scenario.slice(0, 2));
          document.querySelector('.filters button[data-filter="partial"]').click();
          const partialState = {
            hash: location.hash,
            visible: visibleIds(),
            pressed: document.querySelector('.filters button[data-filter="partial"]').getAttribute('aria-pressed'),
          };
          location.hash = '#no_path';
          await new Promise(r => setTimeout(r, 60));
          const noPathVisible = visibleIds();
          document.querySelector('.filters button[data-filter="all"]').click();
          const allVisible = visibleIds().length;
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({
            cardCount: cards.length,
            verified,
            unverified,
            overflowLight,
            themeAttr,
            guideOpen,
            targetHref,
            noToggle,
            partialState,
            noPathVisible,
            allVisible,
          });
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) });
          document.body.appendChild(out);
        }
      })();
    """

    replay_driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          for (let i = 0; i < 80; i++) {
            if (window.__kartoReplay && window.__kartoReplay.getState().active) break;
            await wait(50);
          }
          const st = window.__kartoReplay.getState();
          const selectVal = document.getElementById('scenario-select').value;
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ scenarioId: st.scenarioId, selectVal });
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) });
          document.body.appendChild(out);
        }
      })();
    """

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            rel = self.path.lstrip("/").split("?", 1)[0] or "index.html"
            target = (syn_dir / rel).resolve()
            if not target.is_file() or not target.is_relative_to(syn_dir.resolve()):
                self.send_response(404)
                self.end_headers()
                return
            body = target.read_bytes()
            if rel == "scenarios.html":
                body = (
                    body.decode("utf-8")
                    .replace("</body>", f"<script>{gallery_driver}</script></body>")
                    .encode("utf-8")
                )
            elif rel == "replay.html":
                body = (
                    body.decode("utf-8")
                    .replace("</body>", f"<script>{replay_driver}</script></body>")
                    .encode("utf-8")
                )
            ctype = (
                "text/html; charset=utf-8"
                if rel.endswith(".html")
                else "application/javascript; charset=utf-8"
                if rel.endswith(".js")
                else "application/json; charset=utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        gal = _run_chrome(f"{base}/scenarios.html", gallery_driver, tmp_path)
        assert "error" not in gal, gal
        assert gal["cardCount"] == 10
        assert gal["verified"] == 7 and gal["unverified"] == 3
        assert gal["overflowLight"] is False
        assert gal["noToggle"] is True
        assert gal["themeAttr"] == "light"
        assert gal["guideOpen"] is True
        assert gal["targetHref"] == f"replay.html?scenario={target_id}"
        # Outcome filter: buttons drive the URL hash and hide other kinds.
        assert gal["partialState"]["hash"] == "#partial"
        assert gal["partialState"]["pressed"] == "true"
        assert gal["partialState"]["visible"] == ["02", "05", "07", "08"]
        assert gal["noPathVisible"] == ["04", "09"]
        assert gal["allVisible"] == 10

        # Deep-link over HTTP preselects target scenario in #scenario-select
        deep = _run_chrome(f"{base}/{gal['targetHref']}", replay_driver, tmp_path)
        assert "error" not in deep, deep
        assert deep["scenarioId"] == target_id
        assert deep["selectVal"] == target_id

        # Unknown ?scenario= falls back cleanly to the guided tour (scripted)
        fallback = _run_chrome(f"{base}/replay.html?scenario=does-not-exist", replay_driver, tmp_path)
        assert "error" not in fallback, fallback
        assert fallback["scenarioId"] is None
        assert fallback["selectVal"] == "__scripted__"

        # Phone width (390px) has no horizontal overflow
        phone_out = subprocess.check_output(
            [
                str(CHROME),
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                f"--user-data-dir={tempfile.mkdtemp(dir=tmp_path)}",
                "--window-size=390,844",
                "--virtual-time-budget=4000",
                "--dump-dom",
                f"{base}/scenarios.html",
            ],
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", "replace")
        m = re.search(r'<pre id="browser-result">(.*?)</pre>', phone_out)
        assert m, phone_out
        phone = json.loads(html.unescape(m.group(1)))
        assert "error" not in phone, phone
        assert phone["overflowLight"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    # Deep-link also works over file://
    import shutil

    file_copy = tmp_path / "file_site"
    shutil.copytree(syn_dir, file_copy)
    file_deep = _run_chrome(
        f"{(file_copy / 'replay.html').as_uri()}?scenario={target_id}",
        replay_driver,
        tmp_path,
        inject_into=file_copy / "replay.html",
    )
    assert "error" not in file_deep, file_deep
    assert file_deep["scenarioId"] == target_id
    assert file_deep["selectVal"] == target_id


def test_export_static_landing_page_structure_and_links(exported_sites):
    syn_dir, _ = exported_sites["synthetic"]
    landing = (syn_dir / "index.html").read_text(encoding="utf-8")
    index_data = json.loads((syn_dir / "scenarios/index.json").read_text(encoding="utf-8"))
    count = len(index_data["scenarios"])

    # v3 hero copy, sections, and CTAs.
    assert "MCP Context Graph Proxy" in landing
    assert "Every tool call," in landing and "mapped." in landing
    assert "MCP servers talk." in landing and "None connect the dots." in landing
    assert "Read. Link." in landing
    assert "Along the way" in landing
    assert "Bring your own stack." in landing
    assert "draft_mapping" in landing
    assert 'href="docs/mappings.html"' in landing
    for srv in ("GitHub", "Kubernetes", "Grafana", "Jira", "Salesforce", "Teamwork Desk", "Stripe", "Datadog"):
        assert srv in landing, srv
    assert "From an alert" in landing
    assert "Higher accuracy." in landing and "No made-up links." in landing
    assert "Where Karto fits." in landing
    assert "Pick your path." in landing
    assert "Built on Relate" in landing
    assert "Watch the graph" in landing
    assert 'href="replay.html?scenario&#61;01-bad-deploy-5xx"' in landing
    assert 'href="try.html"' in landing
    assert "Watch a replay" in landing and "Run it yourself" in landing

    # Light by default without JS (markup and hero skin); the switch runs the rest.
    assert '<html lang="en" data-theme="light">' in landing
    assert 'class="kstack sk-light"' in landing
    assert "<!--" + "HERO_" not in landing
    assert "assets/hero-light.png" in landing
    assert (syn_dir / "assets/hero-light.png").is_file()
    assert (syn_dir / "assets/how-it-works.svg").is_file()
    assert 'id="kstack"' in landing and 'id="kstack-svg"' in landing

    # Docs links take precedence on landing ("Read the evaluation", "How it works, in detail").
    assert 'href="docs/evaluation.html"' in landing
    assert 'href="docs/how-it-works.html"' in landing
    assert 'href="docs/where-karto-fits.html"' in landing
    # No evaluation numbers or forbidden general claims on the landing page.
    for forbidden in (
        "87,993",
        "71,333",
        "0.06170",
        "58.33",
        "0 invented links",
        "a few percent more cost",
        "few percent more cost",
    ):
        assert forbidden not in landing, forbidden

    # Featured cards and dynamic scenario count.
    for sid in ("01-bad-deploy-5xx", "03-gitops-promotion", "10-did-the-fix-work"):
        assert f'data-scenario="{sid}"' in landing
    assert f"See all {count} scenarios" in landing
    assert 'href="scenarios.html"' in landing

    # Get-started tiles 2 & 3 include claude mcp add with copy buttons and deep links.
    assert "claude mcp add karto" in landing
    assert "claude mcp add --transport http karto http://127.0.0.1:8000/mcp" in landing
    assert "try.html#have=docker%2Cagent&amp;want=agent-demo" in landing
    assert "try.html#have=docker%2Cagent%2Ck8s&amp;want=own-cluster" in landing
    assert 'href="https://relatedb.ai"' in landing

    # No "receipt" anywhere in user-facing copy.
    for page in ("index.html", "scenarios.html", "try.html"):
        assert "receipt" not in (syn_dir / page).read_text(encoding="utf-8").lower(), page


def test_export_static_scenarios_filter_row(exported_sites):
    syn_dir, _ = exported_sites["synthetic"]
    text = (syn_dir / "scenarios.html").read_text(encoding="utf-8")
    for filter_name in ("all", "positive", "partial", "no_path"):
        assert f'data-filter="{filter_name}"' in text
    assert 'aria-label="Filter scenarios by outcome"' in text
    # Without JS every card stays visible: no card is hidden in the source.
    cards = re.findall(r'<article class="card"[^>]*>', text)
    assert len(cards) == 10
    assert all("hidden" not in card for card in cards)


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_landing_page_hero_theme_and_narrow_width_in_browser(exported_sites, tmp_path):
    import shutil

    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          const img = document.querySelector('.shotbox img');
          img.loading = 'eager';
          img.scrollIntoView();
          if (img.decode) { try { await img.decode(); } catch (e) {} }
          const fig = document.getElementById('kstack');
          fig.scrollIntoView();
          await wait(60);
          const agent = document.getElementById('p-agent');
          const t0Transform = agent.getAttribute('transform');
          await wait(750);
          const t1Transform = agent.getAttribute('transform');
          const result = {
            overflow: document.documentElement.scrollWidth > window.innerWidth,
            imgLoaded: img.naturalWidth > 0,
            theme: document.documentElement.getAttribute('data-theme'),
            noToggle: !document.getElementById('toggle-theme')
              && !!document.querySelector('footer.sitefoot [role="radiogroup"]'),
            skin: fig.classList.contains('sk-light'),
            featured: [...document.querySelectorAll('.cards article.card')].map(c => c.dataset.scenario),
            seeAll: document.querySelector('a.more[href="scenarios.html"]').getAttribute('href'),
            heroTimes: fig.getAttribute('data-times'),
            t0Transform,
            t1Transform,
          };
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify(result); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) }); document.body.appendChild(out);
        }
      })();
    """
    wide = _run_chrome(
        (syn_dir / "index.html").as_uri(),
        driver,
        tmp_path,
        inject_into=syn_dir / "index.html",
        use_cdp=True,
    )
    assert "error" not in wide, wide
    assert wide["overflow"] is False
    assert wide["imgLoaded"] is True
    assert wide["theme"] == "light"
    assert wide["noToggle"] is True
    assert wide["skin"] is True
    assert wide["featured"] == ["01-bad-deploy-5xx", "03-gitops-promotion", "10-did-the-fix-work"]
    assert wide["seeAll"] == "scenarios.html"
    assert wide["heroTimes"], "hero animation did not initialize"
    assert wide["t0Transform"] != wide["t1Transform"], "hero animation did not advance"

    # Reduced motion: show finished static frame with no loop.
    rm_site = tmp_path / "rm_site"
    shutil.copytree(syn_dir, rm_site)
    rm_index = rm_site / "index.html"
    rm_index.write_text(
        rm_index.read_text(encoding="utf-8").replace(
            "<head>",
            "<head><script>window.matchMedia=function(q){return{matches:q.indexOf('prefers-reduced-motion')>=0,media:q,addListener:function(){},removeListener:function(){},addEventListener:function(){},removeEventListener:function(){}};};</script>",
            1,
        ),
        encoding="utf-8",
    )
    rm_driver = r"""
      (async () => {
        try {
          const fig = document.getElementById('kstack');
          const result = {
            heroTimes: fig.getAttribute('data-times'),
            litNodes: document.querySelectorAll('#gnodes .c.h').length,
            agentTransform: document.getElementById('p-agent').getAttribute('transform'),
            edgeOffsets: [...document.querySelectorAll('#glines .gl')].map(el => getComputedStyle(el).strokeDashoffset),
            caption: document.querySelector('#kstack .ks-st').textContent,
          };
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify(result); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) }); document.body.appendChild(out);
        }
      })();
    """
    rm_res = _run_chrome(rm_index.as_uri(), rm_driver, tmp_path, inject_into=rm_index)
    assert "error" not in rm_res, rm_res
    assert rm_res["heroTimes"] is None
    assert rm_res["litNodes"] == 12
    assert rm_res["agentTransform"] is None
    assert all(off in ("0", "0px") for off in rm_res["edgeOffsets"])
    assert "sha256" in rm_res["caption"]

    # Loop: drive requestAnimationFrame with a fake clock past one full cycle
    # (TOT) and check the hero starts its sequence again instead of stopping.
    loop_site = tmp_path / "loop_site"
    shutil.copytree(syn_dir, loop_site)
    loop_index = loop_site / "index.html"
    fake_raf = (
        "<script>(function(){var q=new Map(),id=0,now=0;"
        "window.requestAnimationFrame=function(cb){id+=1;q.set(id,cb);return id;};"
        "window.cancelAnimationFrame=function(i){q.delete(i);};"
        "window.__step=function(n){for(var i=0;i<n;i++){var cbs=[...q.values()];q.clear();"
        "now+=100;cbs.forEach(function(cb){cb(now);});}};})();</script>"
    )
    loop_index.write_text(
        loop_index.read_text(encoding="utf-8").replace("<head>", "<head>" + fake_raf, 1),
        encoding="utf-8",
    )
    loop_driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          const fig = document.getElementById('kstack');
          fig.scrollIntoView();
          await wait(300);
          const cap = () => document.querySelector('#kstack .ks-st').textContent;
          const tot = parseFloat(fig.getAttribute('data-times').split(' ').pop());
          window.__step(3);
          const start = cap();
          const cycle = Math.ceil(tot * 10);
          window.__step(cycle - 5);
          const end = cap();
          window.__step(5);
          const again = cap();
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ tot, start, end, again }); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) }); document.body.appendChild(out);
        }
      })();
    """
    loop_res = _run_chrome(loop_index.as_uri(), loop_driver, tmp_path, inject_into=loop_index)
    assert "error" not in loop_res, loop_res
    assert loop_res["tot"] > 1
    assert loop_res["end"] != loop_res["start"], loop_res
    assert loop_res["again"] == loop_res["start"], loop_res

    narrow_driver = r"""
      (async () => {
        try {
          const img = document.querySelector('.shotbox img');
          img.loading = 'eager';
          img.scrollIntoView();
          if (img.decode) { try { await img.decode(); } catch (e) {} }
          const result = {
            innerWidth: window.innerWidth,
            overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
            imgLoaded: img.naturalWidth > 0,
          };
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify(result); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) }); document.body.appendChild(out);
        }
      })();
    """
    narrow = _run_chrome(
        (syn_dir / "index.html").as_uri(), narrow_driver, tmp_path,
        inject_into=syn_dir / "index.html", width=390,
    )
    assert "error" not in narrow, narrow
    assert narrow["innerWidth"] == 390
    assert narrow["overflow"] is False
    assert narrow["imgLoaded"] is True


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_scenarios_filter_hash_renders_only_matching_cards(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      (async () => {
        const wait = ms => new Promise(r => setTimeout(r, ms));
        const rendered = () => [...document.querySelectorAll('article.card[data-scenario]')]
          .filter(c => getComputedStyle(c).display !== 'none')
          .map(c => c.dataset.scenario.slice(0, 2));
        for (let i = 0; i < 60; i++) {
          if (document.querySelectorAll('article.card').length === 10) break;
          await wait(50);
        }
        const positive = rendered();
        location.hash = '#no_path';
        await wait(80);
        const noPath = rendered();
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({ positive, noPath });
        document.body.appendChild(out);
      })();
    """
    with _review_site_server(syn_dir, driver=driver) as base:
        res = _run_chrome(f"{base}/scenarios.html#positive", driver, tmp_path)
    assert "error" not in res, res
    # Rendered visibility, not just the hidden property: .card sets display:flex.
    assert res["positive"] == ["01", "03", "06", "10"]
    assert res["noPath"] == ["04", "09"]


def test_export_static_docs_pages(exported_sites):
    syn_dir, _ = exported_sites["synthetic"]
    for section, slug, _md_name, title in DOCS_NAV:
        page = syn_dir / "docs" / slug
        assert page.is_file(), f"missing docs/{slug}"
        text = page.read_text(encoding="utf-8")
        assert f"<title>{html.escape(title)} — Karto docs</title>" in text
        assert f'<p class="docs-eyebrow">{html.escape(section)}</p>' in text
        assert '<nav class="docs-side" aria-label="Documentation">' in text
        assert f'<a href="{slug}" aria-current="page">' in text
        assert '<select id="docs-page-select"' in text
        assert f'<option value="{slug}" selected>' in text
        assert "receipt" not in text.lower(), slug

    # Page-specific content checks against source docs.
    quickstart = (syn_dir / "docs/index.html").read_text(encoding="utf-8")
    assert "claude mcp add karto" in quickstart
    assert "claude mcp add --transport http karto http://127.0.0.1:8000/mcp" in quickstart
    assert '<button type="button" class="copy">copy</button>' in quickstart

    how = (syn_dir / "docs/how-it-works.html").read_text(encoding="utf-8")
    assert 'src="../assets/how-it-works.svg"' in how

    eval_page = (syn_dir / "docs/evaluation.html").read_text(encoding="utf-8")
    assert "10 / 10" in eval_page and "1 / 1" in eval_page
    assert (
        'href="https://github.com/alterminder/karto/blob/main/docs/research/evaluation-log.md"'
        in eval_page
    )
    assert "not zero invented links" in eval_page.lower()
    assert "not a uniform" not in eval_page.lower() or "depends on the model" in eval_page.lower()


def test_export_static_shared_header_every_page(exported_sites):
    syn_dir, _ = exported_sites["synthetic"]
    pages: list[tuple[Path, str, str | None]] = [
        (Path("index.html"), "", "home"),
        (Path("scenarios.html"), "", "scenarios"),
        (Path("try.html"), "", "try"),
        (Path("replay.html"), "", None),
        *((Path("docs") / slug, "../", "docs") for _sec, slug, _md, _title in DOCS_NAV),
    ]
    for rel, prefix, active in pages:
        text = (syn_dir / rel).read_text(encoding="utf-8")
        header_m = re.search(r'<header class="site">.*?</header>', text, re.S)
        assert header_m, f"missing <header class=\"site\"> on {rel}"
        hdr = header_m.group(0)
        assert 'id="karto-logo-m"' in hdr, rel
        assert f'href="{prefix}index.html"' in hdr, rel
        assert f'href="{prefix}scenarios.html"' in hdr, rel
        assert f'href="{prefix}docs/index.html"' in hdr, rel
        assert f'href="{prefix}try.html"' in hdr, rel
        assert "https://github.com/alterminder/karto" in hdr, rel
        gh_m = re.search(r'<a class="gh"[^>]*>(.*?)</a>', hdr, re.S)
        assert gh_m and "GitHub" not in gh_m.group(1), f"GitHub link has visible text on {rel}"

        if active == "home":
            assert 'class="wordmark" href="index.html" aria-current="page"' in hdr, rel
        elif active == "scenarios":
            assert 'href="scenarios.html" aria-current="page"' in hdr, rel
        elif active == "try":
            assert 'href="try.html" aria-current="page"' in hdr, rel
        elif active == "docs":
            assert f'href="{prefix}docs/index.html" aria-current="page"' in hdr, rel
        else:
            assert "aria-current" not in hdr, rel

        # The three-way theme switch sits in the header right after the GitHub
        # icon on every page, and again in the slim footer everywhere but the
        # player. The sun/moon toggle is gone.
        assert 'id="toggle-theme"' not in text, rel
        assert text.count('role="radiogroup" aria-label="Colour theme"') == 1, rel
        assert text.count(THEME_SWITCH_HTML) == 1, rel
        assert re.search(r'<a class="gh"[^>]*>.*?</a>\s*(?:<!--.*?-->\s*)?' + re.escape(THEME_SWITCH_HTML), hdr, re.S), rel
        assert text.count('<footer class="sitefoot">') == 1, rel
        assert "/blob/main/LICENSE" in text and "© 2026 Karto" in text, rel
        assert THEME_BOOT_JS in text, rel
        footer_copies = text.count('role="radiogroup" aria-label="Colour theme (footer)"')
        assert footer_copies == (0 if rel == Path("replay.html") else 1), rel


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_landing_theme_switch_swaps_hero_skin_and_persists(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      (async () => {
        const out = o => { const p = document.createElement('pre'); p.id = 'browser-result';
          p.textContent = JSON.stringify(o); document.body.appendChild(p); };
        try {
          const d = document.documentElement, fig = document.getElementById('kstack');
          const hero = () => getComputedStyle(document.querySelector('.hanim')).backgroundColor;
          const lum = c => { const [r, g, b] = c.match(/[\d.]+/g).slice(0, 3).map(v => {
            v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
            return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
          const labContrast = () => { const bg = lum(getComputedStyle(document.body).backgroundColor);
            return Math.min(...[...document.querySelectorAll('.stp-lab')].map(l => {
              const fg = lum(getComputedStyle(l).color);
              return (Math.max(fg, bg) + 0.05) / (Math.min(fg, bg) + 0.05); })); };
          const shot = () => [...document.querySelectorAll('.shotbox img')]
            .filter(i => getComputedStyle(i).display !== 'none').map(i => i.getAttribute('src'));
          const checked = (where = 'footer.sitefoot') => [...document.querySelectorAll(`${where} [role="radio"]`)]
            .filter(b => b.getAttribute('aria-checked') === 'true').map(b => b.dataset.themeSet);
          const tabbable = where => [...document.querySelectorAll(`${where} [role="radio"]`)]
            .filter(b => b.tabIndex === 0).map(b => b.dataset.themeSet);
          const before = sessionStorage.getItem('first');
          if (!before) {
            const first = { theme: d.dataset.theme, skin: fig.className, hero: hero(), shot: shot(), lab: labContrast(), visible:
              getComputedStyle(document.querySelector('footer.sitefoot .tsw')).display !== 'none' };
            document.querySelector('footer.sitefoot [data-theme-set="neo"]').click();
            first.neo = { theme: d.dataset.theme, skin: fig.className, hero: hero(), checked: checked(), shot: shot(), lab: labContrast(),
              stored: localStorage.getItem('karto-color-scheme') };
            document.querySelector('footer.sitefoot [data-theme-set="dark"]').click();
            first.dark = { theme: d.dataset.theme, skin: fig.className, hero: hero(), checked: checked(), shot: shot(), lab: labContrast(),
              bg: getComputedStyle(document.body).backgroundColor, header: checked('header.site') };
            // The header copy drives the same state; the footer copy follows.
            const hsw = document.querySelector('header.site .tsw-h');
            document.querySelector('header.site [data-theme-set="neo"]').click();
            first.header = { theme: d.dataset.theme, skin: fig.className, hero: hero(), footer: checked(), own: checked('header.site'),
              footerTab: tabbable('footer.sitefoot'), visible: getComputedStyle(hsw).display !== 'none',
              label: hsw.getAttribute('aria-label'),
              footerLabel: document.querySelector('footer.sitefoot .tsw').getAttribute('aria-label'),
              afterGh: hsw.previousElementSibling.classList.contains('gh') };
            document.querySelector('header.site [data-theme-set="dark"]').click();
            sessionStorage.setItem('first', JSON.stringify(first));
            location.reload();
            return;
          }
          out({ first: JSON.parse(before), reloaded: { theme: d.dataset.theme, skin: fig.className, checked: checked(), shot: shot() } });
        } catch (e) { out({ error: String(e) }); }
      })();
    """
    with _review_site_server(syn_dir, driver=driver) as base:
        res = _run_chrome(f"{base}/index.html?t=9", driver, tmp_path, use_cdp=True)
    assert "error" not in res, res
    first = res["first"]
    assert first["theme"] == "light" and "sk-light" in first["skin"] and first["visible"]
    assert first["hero"] == "rgb(245, 245, 245)"
    assert first["neo"]["theme"] == "neo" and "sk-neo" in first["neo"]["skin"]
    assert "sk-light" not in first["neo"]["skin"]
    assert first["neo"]["hero"] == "rgb(245, 247, 250)"
    assert first["neo"]["checked"] == ["neo"] and first["neo"]["stored"] == "neo"
    assert first["dark"]["theme"] == "dark" and "sk-dark" in first["dark"]["skin"]
    assert first["dark"]["hero"] == "rgb(12, 13, 15)" and first["dark"]["bg"] == "rgb(5, 5, 5)"
    assert first["dark"]["checked"] == ["dark"] and first["dark"]["header"] == ["dark"]
    hdr = first["header"]
    assert hdr["visible"] and hdr["afterGh"]
    assert hdr["label"] == "Colour theme" and hdr["footerLabel"] == "Colour theme (footer)"
    assert hdr["theme"] == "neo" and "sk-neo" in hdr["skin"] and hdr["hero"] == "rgb(245, 247, 250)"
    assert hdr["own"] == ["neo"] and hdr["footer"] == ["neo"] and hdr["footerTab"] == ["neo"]
    # The choice survives a reload, hero skin included.
    assert res["reloaded"]["theme"] == "dark" and "sk-dark" in res["reloaded"]["skin"]
    assert res["reloaded"]["checked"] == ["dark"]
    # Numbered step labels are small text: at least 4.5:1 in every theme.
    for state in (first, first["neo"], first["dark"]):
        assert state["lab"] >= 4.5, state
    # The player screenshot follows the theme: dark only for Dark.
    assert first["shot"] == ["assets/hero-light.png"]
    assert first["neo"]["shot"] == ["assets/hero-light.png"]
    assert first["dark"]["shot"] == ["assets/hero-dark.png"]
    assert res["reloaded"]["shot"] == ["assets/hero-dark.png"]


def test_player_theme_switch_matches_site_copy():
    """viewer_page.html is served live too, so it carries copies of the shared
    switch markup, script and CSS; they must stay identical to site_v3."""
    from site_v3 import SITE_CHROME_CSS, THEME_SWITCH_JS, render_footer
    from karto.viewer import PAGE_PATH

    page = PAGE_PATH.read_text(encoding="utf-8")
    for part in (THEME_BOOT_JS, THEME_SWITCH_HTML, THEME_SWITCH_JS, SITE_CHROME_CSS,
                 render_footer(switch=False)):
        assert page.count(part) == 1, part[:60]


def test_landing_layout_lists(exported_sites):
    syn_dir, _ = exported_sites["synthetic"]
    landing = (syn_dir / "index.html").read_text(encoding="utf-8")
    # Get started: three list rows, the title is the row's link, commands kept.
    picks = re.search(r'<ul class="picks">(.*?)</ul>', landing, re.S).group(1)
    rows = re.findall(r'<li class="pick rv".*?</li>', picks, re.S)
    assert len(rows) == 3
    assert [re.search(r'class="pick-a" href="([^"]+)"', r).group(1) for r in rows] == [
        "scenarios.html",
        "try.html#have=docker%2Cagent&amp;want=agent-demo",
        "try.html#have=docker%2Cagent%2Ck8s&amp;want=own-cluster",
    ]
    for meta in ("no setup", "about 5 min", "about 20 min · read-only"):
        assert f'<span class="meta">{meta}</span>' in picks
    assert picks.count("data-copy-box") == 2 and picks.count('class="go"') == 3
    # What Karto does: one column of three numbered steps, no dot-dash markers.
    steps = re.search(r'<ol class="steps">(.*?)</ol>', landing, re.S).group(1)
    labels = re.findall(r'<p class="stp-lab">([^<]+)</p>', steps)
    assert labels == ["01 / reads every call", "02 / links what matches", "03 / keeps it usable"]
    assert steps.count('class="stp-code"') == 3 and steps.count('class="stp-res') == 3
    for text in ("passed", "refused", "image tag", "5 records · 4 links", "path_0005.rl · sha256 5c5a…"):
        assert text in steps
    # The slim footer sits after the dark closing section.
    assert landing.index('<section class="foot"') < landing.index('<footer class="sitefoot">')


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_landing_hero_skin_is_right_before_the_switch_script_runs(exported_sites, tmp_path):
    """The hero must not paint light on a dark load: a probe parsed right after
    the hero (before the footer's switch script) reads its computed colours."""
    import shutil

    syn_dir, _ = exported_sites["synthetic"]
    site = tmp_path / "site"
    shutil.copytree(syn_dir, site)
    index = site / "index.html"
    page = index.read_text(encoding="utf-8")
    probe = (
        "<script>(function(){var f=document.getElementById('kstack'),cs=getComputedStyle(f);"
        "window.__probe={theme:document.documentElement.dataset.theme,cls:f.className,"
        "acc:cs.getPropertyValue('--acc').trim(),paper:cs.getPropertyValue('--paper').trim(),"
        "hero:getComputedStyle(document.querySelector('.hanim')).backgroundColor,"
        "switchBound:!!document.querySelector('footer.sitefoot')}})();</script>"
    )
    marker = "</figure></section>"
    assert page.count(marker) == 1
    index.write_text(page.replace(marker, marker + probe), encoding="utf-8")
    driver = r"""
      (() => {
        const out = o => { const p = document.createElement('pre'); p.id = 'browser-result';
          p.textContent = JSON.stringify(o); document.body.appendChild(p); };
        const want = ['dark', 'neo', 'light'], i = +(sessionStorage.getItem('i') || -1);
        const seen = JSON.parse(sessionStorage.getItem('seen') || '[]');
        if (i >= 0) seen.push(window.__probe);
        if (i + 1 < want.length) {
          sessionStorage.setItem('seen', JSON.stringify(seen));
          sessionStorage.setItem('i', String(i + 1));
          localStorage.setItem('karto-color-scheme', want[i + 1]);
          location.reload();
          return;
        }
        out({ seen });
      })();
    """
    with _review_site_server(site, driver=driver) as base:
        res = _run_chrome(f"{base}/index.html?t=9", driver, tmp_path, use_cdp=True)
    dark, neo, light = res["seen"]
    for probe_res in (dark, neo, light):
        # Parsed before the footer and its switch script: the class is still the default.
        assert probe_res["switchBound"] is False and "sk-light" in probe_res["cls"], probe_res
    assert dark["theme"] == "dark" and dark["acc"] == "#f08a59" and dark["paper"] == "#0c0d0f"
    assert dark["hero"] == "rgb(12, 13, 15)"
    assert neo["theme"] == "neo" and neo["acc"] == "#0a6190" and neo["hero"] == "rgb(245, 247, 250)"
    assert light["theme"] == "light" and light["acc"] == "#bf4520" and light["hero"] == "rgb(245, 245, 245)"
