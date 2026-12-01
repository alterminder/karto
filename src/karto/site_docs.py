"""Render the Markdown documentation in ``docs/site/`` for ``karto export-static``."""

from __future__ import annotations

import html
import re
import shutil
from pathlib import Path

from .resources import bundled_replay_dir, checkout_replay_dir
from .site_v3 import (
    SHARED_HEADER_CSS,
    V3_TOKENS_CSS,
    add_site_chrome,
    font_face_css,
    render_header,
)

DOCS_NAV: tuple[tuple[str, str, str, str], ...] = (
    ("Get started", "index.html", "quickstart.md", "Quickstart"),
    ("Guides", "connect-your-agent.html", "connect-your-agent.md", "Connect Karto to your agent"),
    ("Guides", "run-on-your-cluster.html", "run-on-your-cluster.md", "Run Karto against your cluster"),
    ("Guides", "behind-agentgateway.html", "behind-agentgateway.md", "Put Karto behind agentgateway"),
    ("Guides", "connections-and-credentials.html", "connections-and-credentials.md", "Manage connections and credentials"),
    ("Guides", "map-a-new-server.html", "map-a-new-server.md", "Map a new MCP server"),
    ("Guides", "handoff.html", "handoff.md", "Hand off a fix with limited access"),
    ("Reference", "tools.html", "tools.md", "Tools the agent gets"),
    ("Reference", "cli.html", "cli.md", "CLI reference"),
    ("Reference", "configuration.html", "configuration.md", "Configuration"),
    ("Reference", "mappings.html", "mappings.md", "Mappings"),
    ("Reference", "read-only-policy.html", "read-only-policy.md", "Read-only policy"),
    ("Concepts", "how-it-works.html", "how-it-works.md", "How it works"),
    ("Concepts", "where-karto-fits.html", "where-karto-fits.md", "Where Karto fits"),
    ("Concepts", "what-is-kept.html", "what-is-kept.md", "What is kept and what is deleted"),
    ("Concepts", "integrations.html", "integrations.md", "How Karto fits with other tools"),
    ("Concepts", "evaluation.html", "evaluation.md", "Evaluation results"),
)

_DOCS_CSS = """
*,*::before,*::after{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{
  margin:0;background:var(--bg);color:var(--ink);
  font:400 17px/1.62 var(--font);
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;
}
a{color:inherit}
:focus-visible{outline:3px solid var(--focus);outline-offset:3px;border-radius:8px}
.skip-link{
  position:absolute;left:12px;top:-60px;z-index:30;
  background:var(--ink);color:var(--bg);padding:10px 16px;border-radius:999px;
  text-decoration:none;font:500 13px/1 var(--mono);
}
.skip-link:focus{top:12px}
.wrap{max-width:1320px;margin:0 auto;padding:0 var(--m) 80px}
.docs-shell{
  display:grid;grid-template-columns:250px minmax(0,1fr);
  gap:24px 56px;align-items:start;padding-top:28px;
}
.docs-side{
  position:sticky;top:24px;
  display:flex;flex-direction:column;gap:20px;
  padding:20px;background:var(--panel);border:1px solid var(--line);border-radius:16px;
}
.docs-group-title{
  margin:0 0 8px;font:500 11px/1 var(--mono);letter-spacing:.08em;
  text-transform:uppercase;color:var(--soft);
}
.docs-side ul{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:2px}
.docs-side a{
  display:block;padding:7px 10px;border-radius:8px;text-decoration:none;
  font-size:14.5px;line-height:1.35;color:var(--muted);
}
.docs-side a:hover{color:var(--ink);background:var(--chip)}
.docs-side a[aria-current="page"]{
  color:var(--ink);background:var(--accent-tint);font-weight:600;
}
.docs-mobile-nav{display:none;margin-bottom:20px}
.docs-mobile-nav label{
  display:block;margin-bottom:6px;font:500 11px/1 var(--mono);
  letter-spacing:.08em;text-transform:uppercase;color:var(--muted);
}
.docs-mobile-nav select{
  width:100%;min-height:42px;padding:8px 12px;border-radius:10px;
  border:1px solid var(--line-strong);background:var(--panel);color:var(--ink);
  font:500 14px/1.3 var(--font);
}
.docs-main{min-width:0}
.docs-article{
  max-width:70ch;background:var(--panel);border:1px solid var(--line);
  border-radius:16px;padding:36px 40px;
}
.docs-eyebrow{
  margin:0 0 10px;font:500 12px/1 var(--mono);letter-spacing:.08em;
  text-transform:uppercase;color:var(--muted);
}
.docs-article h1{
  margin:0 0 18px;font:600 clamp(32px,3.6vw,46px)/1.04 var(--font);
  letter-spacing:-.035em;
}
.docs-article h2{
  margin:36px 0 12px;padding-top:20px;border-top:1px solid var(--line);
  font:600 24px/1.15 var(--font);letter-spacing:-.025em;
}
.docs-article h3{
  margin:24px 0 8px;font:600 18px/1.25 var(--font);letter-spacing:-.015em;
}
.docs-article p{margin:0 0 16px;color:var(--ink)}
.docs-article>p:first-of-type{font-size:18px;color:var(--ink)}
.docs-article ul,.docs-article ol{margin:0 0 16px;padding-left:22px}
.docs-article li{margin:6px 0}
.docs-article a{color:var(--accent);text-underline-offset:2px}
.docs-article a:hover{color:var(--accent-hover)}
.docs-article code{
  font:400 .88em/1.4 var(--mono);background:var(--chip);
  padding:2px 6px;border-radius:6px;overflow-wrap:anywhere;
}
.docs-article img{
  max-width:100%;height:auto;display:block;margin:20px 0;
  border:1px solid var(--line);border-radius:12px;background:#fff;padding:10px;
  cursor:zoom-in;
}
.docs-article img:hover{border-color:var(--line-strong)}
.img-lightbox{
  width:min(96vw,1584px);max-width:96vw;max-height:94vh;border:0;padding:0;margin:auto;
  background:transparent;overflow:visible;
}
.img-lightbox::backdrop{background:rgba(5,5,5,.82)}
.img-lightbox-inner{
  display:flex;flex-direction:column;max-width:96vw;max-height:94vh;
  background:var(--panel);border:1px solid var(--line-strong);border-radius:14px;
  overflow:hidden;box-shadow:0 24px 60px rgba(0,0,0,.45);
}
.img-lightbox-bar{
  display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:10px 14px;border-bottom:1px solid var(--line);background:var(--panel-2);
}
.img-lightbox-cap{
  font:500 13px/1.3 var(--font);color:var(--ink);
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
}
.img-lightbox-actions{display:flex;align-items:center;gap:8px;flex:none}
.img-lightbox-stage{
  overflow:auto;background:#fff;padding:12px;display:flex;justify-content:center;
}
.img-lightbox-stage img{
  display:block;width:100%;height:auto;max-height:calc(94vh - 80px);
  object-fit:contain;cursor:zoom-in;
}
.img-lightbox-stage.zoomed{justify-content:flex-start}
.img-lightbox-stage.zoomed img{
  width:auto;min-width:100%;max-width:none;max-height:none;
  object-fit:initial;cursor:zoom-out;
}
.code-wrap{
  margin:18px 0;border:1px solid var(--line);border-radius:12px;
  background:var(--panel-2);overflow:hidden;
}
.code-bar{
  display:flex;align-items:center;justify-content:space-between;gap:10px;
  padding:8px 12px;border-bottom:1px solid var(--line);
  font:500 11.5px/1 var(--mono);color:var(--muted);
}
.code-wrap pre{
  margin:0;padding:14px 16px;overflow-x:auto;
  font:400 13px/1.55 var(--mono);color:var(--ink);
}
.code-wrap pre code{background:transparent;padding:0;font-size:13px;overflow-wrap:normal}
.copy{
  flex:none;font:500 12px/1 var(--mono);padding:6px 11px;border-radius:8px;
  border:1px solid var(--line);background:var(--panel);color:var(--ink);cursor:pointer;
}
.copy:hover{border-color:var(--line-strong)}
.table-wrap{margin:18px 0;overflow-x:auto;border:1px solid var(--line);border-radius:12px}
.docs-article table{width:100%;border-collapse:collapse;font-size:14.5px;line-height:1.45}
.docs-article th,.docs-article td{
  padding:10px 14px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top;
}
.docs-article thead th{
  background:var(--panel-2);font:500 12px/1.3 var(--mono);
  text-transform:uppercase;letter-spacing:.05em;color:var(--muted);
}
.docs-article tbody tr:last-child td{border-bottom:0}
.docs-pager{
  margin-top:36px;padding-top:20px;border-top:1px solid var(--line);
  display:flex;flex-wrap:wrap;justify-content:space-between;gap:12px;
}
.docs-pager a{
  display:inline-flex;flex-direction:column;gap:4px;padding:12px 16px;
  border:1px solid var(--line);border-radius:12px;text-decoration:none;
  background:var(--panel-2);min-width:160px;color:var(--ink);
}
.docs-pager a:hover{border-color:var(--line-strong);color:var(--ink)}
.docs-pager span{font:500 11px/1 var(--mono);text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.docs-pager strong{font:600 15px/1.25 var(--font)}
@media (max-width:900px){
  .docs-shell{grid-template-columns:minmax(0,1fr);gap:16px;padding-top:16px}
  .docs-side{display:none}
  .docs-mobile-nav{display:block}
  .docs-article{padding:24px 20px}
}
"""

_COPY_JS = """<script>
document.querySelectorAll('.code-wrap .copy').forEach(function (btn) {
  btn.addEventListener('click', function () {
    var code = btn.closest('.code-wrap').querySelector('pre code');
    if (!code) return;
    var done = function () {
      btn.textContent = 'copied';
      setTimeout(function () { btn.textContent = 'copy'; }, 1400);
    };
    if (navigator.clipboard) navigator.clipboard.writeText(code.textContent).then(done, done);
    else done();
  });
});
(function () {
  var dlg = null;
  function ensureLightbox() {
    if (dlg) return dlg;
    dlg = document.createElement('dialog');
    dlg.className = 'img-lightbox';
    dlg.setAttribute('aria-label', 'Enlarged diagram');
    dlg.innerHTML =
      '<div class="img-lightbox-inner">' +
        '<div class="img-lightbox-bar">' +
          '<span class="img-lightbox-cap"></span>' +
          '<div class="img-lightbox-actions">' +
            '<button type="button" class="copy img-lb-zoom">Zoom 100%</button>' +
            '<button type="button" class="copy img-lb-close">Close</button>' +
          '</div>' +
        '</div>' +
        '<div class="img-lightbox-stage"><img></div>' +
      '</div>';
    document.body.appendChild(dlg);
    var stage = dlg.querySelector('.img-lightbox-stage');
    var zoomBtn = dlg.querySelector('.img-lb-zoom');
    var closeBtn = dlg.querySelector('.img-lb-close');
    var fullImg = stage.querySelector('img');
    function toggleZoom() {
      var z = stage.classList.toggle('zoomed');
      zoomBtn.textContent = z ? 'Fit' : 'Zoom 100%';
    }
    zoomBtn.addEventListener('click', toggleZoom);
    fullImg.addEventListener('click', toggleZoom);
    closeBtn.addEventListener('click', function () { dlg.close(); });
    dlg.addEventListener('click', function (e) { if (e.target === dlg) dlg.close(); });
    return dlg;
  }
  function openImage(img) {
    var d = ensureLightbox();
    var stage = d.querySelector('.img-lightbox-stage');
    var zoomBtn = d.querySelector('.img-lb-zoom');
    var fullImg = stage.querySelector('img');
    var cap = d.querySelector('.img-lightbox-cap');
    stage.classList.remove('zoomed');
    zoomBtn.textContent = 'Zoom 100%';
    fullImg.src = img.currentSrc || img.src;
    fullImg.alt = img.alt || '';
    cap.textContent = img.alt || 'Diagram';
    d.showModal();
  }
  document.querySelectorAll('.docs-article img').forEach(function (img) {
    img.tabIndex = 0;
    img.setAttribute('role', 'button');
    img.title = 'Click to enlarge';
    img.addEventListener('click', function () { openImage(img); });
    img.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        openImage(img);
      }
    });
  });
})();
</script>"""


def docs_site_dir() -> Path | None:
    """Locate ``docs/site`` from the checkout, cwd, or packaged wheel resources."""
    candidates: list[Path] = [Path("docs/site")]
    checkout = checkout_replay_dir()
    if checkout is not None:
        candidates.insert(0, checkout / "docs" / "site")
    bundled = bundled_replay_dir()
    if bundled is not None:
        candidates.append(bundled / "docs_site")
    for candidate in candidates:
        if candidate.is_dir() and (candidate / "quickstart.md").is_file():
            return candidate.resolve()
    return None


def _render_markdown(md_text: str) -> str:
    """Render Markdown via pinned ``markdown-it-py`` (HTML disabled)."""
    from markdown_it import MarkdownIt  # core dependency (also required by rich)

    md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
    rendered = md.render(md_text)

    # Wrap fenced/indented code blocks with a header bar and copy button.
    def _wrap_code(match: re.Match[str]) -> str:
        lang = match.group(1) or "text"
        code_inner = match.group(2)
        lang_cls = f' class="language-{html.escape(lang, quote=True)}"' if match.group(1) else ""
        return (
            '<div class="code-wrap">'
            f'<div class="code-bar"><span>{html.escape(lang)}</span>'
            '<button type="button" class="copy">copy</button></div>'
            f"<pre><code{lang_cls}>{code_inner}</code></pre>"
            "</div>"
        )

    rendered = re.sub(
        r'<pre><code(?:\s+class="language-([^"]+)")?>(.*?)</code></pre>',
        _wrap_code,
        rendered,
        flags=re.S,
    )
    rendered = re.sub(
        r"<table>(.*?)</table>",
        r'<div class="table-wrap"><table>\1</table></div>',
        rendered,
        flags=re.S,
    )
    rendered = re.sub(
        r'(<img\b[^>]*\bsrc=")([^/"\':]+\.svg)(")',
        r"\1../assets/\2\3",
        rendered,
    )
    # Sources link sibling docs as .md and site pages as https://karto.im/ so
    # they also work on GitHub; the exported site uses its own relative pages.
    md_to_slug = {md: slug for _section, slug, md, _title in DOCS_NAV}
    rendered = re.sub(
        r'href="([a-z-]+\.md)(#[^"]*)?"',
        lambda m: f'href="{md_to_slug.get(m.group(1), m.group(1))}{m.group(2) or ""}"',
        rendered,
    )
    return rendered.replace('href="https://karto.im/', 'href="../')


def _build_sidebar(current_slug: str) -> str:
    """Render the desktop left sidebar navigation."""
    groups: list[tuple[str, list[tuple[str, str]]]] = []
    for section, slug, _md, title in DOCS_NAV:
        if not groups or groups[-1][0] != section:
            groups.append((section, []))
        groups[-1][1].append((slug, title))

    parts: list[str] = []
    for section, items in groups:
        lis = "".join(
            f'<li><a href="{slug}"{" aria-current=\"page\"" if slug == current_slug else ""}>'
            f"{html.escape(title)}</a></li>"
            for slug, title in items
        )
        parts.append(
            f'<div><p class="docs-group-title">{html.escape(section)}</p><ul>{lis}</ul></div>'
        )
    return (
        '<nav class="docs-side" aria-label="Documentation">'
        + "".join(parts)
        + "</nav>"
    )


def _build_mobile_select(current_slug: str) -> str:
    """Render the phone-width page selector."""
    groups: list[tuple[str, list[tuple[str, str]]]] = []
    for section, slug, _md, title in DOCS_NAV:
        if not groups or groups[-1][0] != section:
            groups.append((section, []))
        groups[-1][1].append((slug, title))

    optgroups: list[str] = []
    for section, items in groups:
        opts = "".join(
            f'<option value="{slug}"{" selected" if slug == current_slug else ""}>'
            f"{html.escape(title)}</option>"
            for slug, title in items
        )
        optgroups.append(f'<optgroup label="{html.escape(section, quote=True)}">{opts}</optgroup>')

    return (
        '<div class="docs-mobile-nav">'
        '<label for="docs-page-select">Documentation page</label>'
        '<select id="docs-page-select" onchange="if(this.value)location.href=this.value">'
        + "".join(optgroups)
        + "</select></div>"
    )


def render_docs_page(
    *,
    section: str,
    slug: str,
    title: str,
    md_text: str,
    prev_item: tuple[str, str] | None,
    next_item: tuple[str, str] | None,
) -> str:
    """Render one complete HTML documentation page."""
    body_html = _render_markdown(md_text)
    pager_parts: list[str] = []
    if prev_item is not None:
        pager_parts.append(
            f'<a href="{prev_item[0]}"><span>Previous</span><strong>{html.escape(prev_item[1])}</strong></a>'
        )
    else:
        pager_parts.append("<span></span>")
    if next_item is not None:
        pager_parts.append(
            f'<a href="{next_item[0]}" style="text-align:right"><span>Next</span>'
            f"<strong>{html.escape(next_item[1])}</strong></a>"
        )
    pager_html = f'<nav class="docs-pager" aria-label="Page navigation">{"".join(pager_parts)}</nav>'

    return add_site_chrome(
        "<!DOCTYPE html>\n"
        '<html lang="en" data-theme="light">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light">\n'
        f"<title>{html.escape(title)} — Karto docs</title>\n"
        '<link rel="icon" href="../assets/favicon.svg" type="image/svg+xml">\n'
        "<style>\n"
        f"{font_face_css('../')}\n"
        f"{V3_TOKENS_CSS}\n"
        f"{SHARED_HEADER_CSS}\n"
        f"{_DOCS_CSS}\n"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        '<a class="skip-link" href="#docs-content">Skip to content</a>\n'
        '<div class="wrap">\n'
        f"  {render_header('docs', prefix='../')}\n"
        '  <div class="docs-shell">\n'
        f"    {_build_sidebar(slug)}\n"
        '    <main class="docs-main" id="docs-content">\n'
        f"      {_build_mobile_select(slug)}\n"
        '      <article class="docs-article">\n'
        f'        <p class="docs-eyebrow">{html.escape(section)}</p>\n'
        f"        {body_html}\n"
        f"        {pager_html}\n"
        "      </article>\n"
        "    </main>\n"
        "  </div>\n"
        "</div>\n"
        f"{_COPY_JS}\n"
        "</body>\n"
        "</html>\n"
    )


def export_docs(out: Path) -> list[str]:
    """Render all Markdown docs in ``docs/site/`` into ``out/docs/``."""
    from .demo import assert_export_safe

    src_dir = docs_site_dir()
    if src_dir is None:
        return []

    docs_out = out / "docs"
    docs_out.mkdir(parents=True, exist_ok=True)
    # The architecture diagram ships with the docs sources, so wheel and
    # Docker exports have it without a checkout.
    (out / "assets").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src_dir / "how-it-works.svg", out / "assets" / "how-it-works.svg")
    shutil.copyfile(
        src_dir / "kagent-fix-architecture.svg",
        out / "assets" / "kagent-fix-architecture.svg",
    )
    exported: list[str] = []
    for idx, (section, slug, md_name, title) in enumerate(DOCS_NAV):
        md_path = src_dir / md_name
        md_text = md_path.read_text(encoding="utf-8")
        prev_item = (DOCS_NAV[idx - 1][1], DOCS_NAV[idx - 1][3]) if idx > 0 else None
        next_item = (
            (DOCS_NAV[idx + 1][1], DOCS_NAV[idx + 1][3])
            if idx + 1 < len(DOCS_NAV)
            else None
        )
        page_html = render_docs_page(
            section=section,
            slug=slug,
            title=title,
            md_text=md_text,
            prev_item=prev_item,
            next_item=next_item,
        )
        assert_export_safe(page_html)
        (docs_out / slug).write_text(page_html, encoding="utf-8")
        exported.append(f"docs/{slug}")
    return exported
