"""Shared v3 design tokens, header, logo, favicon, and font asset helpers."""

from __future__ import annotations

import html
import shutil
from pathlib import Path

REPO_URL = "https://github.com/alterminder/karto"

# Hero animation skin: "light" (terracotta hero, default per docs/site-v3-spec.md) or
# "neo" (teal hero).
HERO_SKIN = "light"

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

LOGO_OPTION_3_SVG = (
    '<svg class="lg" width="26" height="26" viewBox="0 0 32 32" '
    f'aria-hidden="true" focusable="false">{_LOGO_OPTION_3_INNER}</svg>'
)

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32" '
    f'style="--lg-ink:#111214">{_LOGO_OPTION_3_INNER}</svg>\n'
)

GH_MARK_SVG = (
    '<svg class="ghm" viewBox="0 0 16 16" aria-hidden="true" focusable="false">'
    '<path fill="currentColor" d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59'
    ".4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23"
    "-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23 .82 .72 1.21 "
    "1.87 .87 2.33 .66 .07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59"
    ".82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2 .82 .64-.18 1.32-.27 2-.27.68 "
    "0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 "
    '1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 '
    '2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"/></svg>'
)

V3_TOKENS_CSS = (
    ":root{"
    '--font:"Instrument Sans",system-ui,-apple-system,"Segoe UI",sans-serif;'
    '--mono:"Geist Mono",ui-monospace,Menlo,monospace;'
    "--serif:var(--font);"
    "--bg:#fafafa;--panel:#fff;--panel-2:#f4f4f5;--ink:#111214;"
    "--muted:#62666d;--soft:#8a8f98;--line:#e6e6e9;--line-strong:#d4d4d8;"
    "--chip:#f1f1f3;--accent:#e2500e;--accent-hover:#c8450b;--accent-tint:#fff0e8;"
    "--on-accent:#fff;--btn:#111214;--btn-hover:#2b2d31;--btn-on:#fff;"
    "--focus:#e2500e;--pos:#2f7a3b;--pos-bg:#e8f4ea;--part:#8a5a00;"
    "--part-bg:#fbf1dc;--neg:#b42318;--inv:#111214;--inv-ink:#f4f4f5;"
    "--inv-line:#2a2b2f;--code:#16171a;--m:clamp(16px,3vw,40px);"
    "--lg-ink:#111214;--lg-acc:#e2500e;--hero-bg:#f5f7fa;"
    "--foot-acc:#e2500e;--foot-acc-hover:#f06526;"
    "}"
)

SHARED_HEADER_CSS = (
    ".site{display:flex;align-items:center;gap:6px;padding:18px 0;flex-wrap:wrap}"
    '.wordmark{display:inline-flex;align-items:center;gap:8px;font:400 23px/1 "Momo Trust Display",var(--font);'
    "letter-spacing:-.01em;text-decoration:none;margin-right:auto;color:var(--ink)}"
    ".wordmark .lg{width:26px;height:26px;flex:none;display:block}"
    ".site-nav{display:flex;gap:2px;flex-wrap:wrap;align-items:center}"
    ".site-nav a{padding:9px 14px;border-radius:999px;text-decoration:none;"
    'font:500 13px/1 var(--mono);color:var(--muted)}'
    ".site-nav a:hover{color:var(--ink);background:var(--chip)}"
    '.site-nav a[aria-current="page"]{color:var(--ink);background:var(--chip)}'
    ".gh{display:grid;place-items:center;width:40px;height:40px;border-radius:999px;"
    "color:var(--ink);margin-left:4px;flex:none}"
    ".gh:hover{background:var(--chip)}"
    ".ghm{width:22px;height:22px;display:block}"
    "@media (max-width:700px){.site-nav a{padding:9px 9px}}"
)

_FONT_FILES = (
    "instrument-sans-latin.woff2",
    "geist-mono-latin.woff2",
    "momo-trust-display-karto.woff2",
    "OFL-InstrumentSans.txt",
    "OFL-Geist.txt",
)


def font_face_css(prefix: str = "") -> str:
    """Return @font-face declarations referencing self-hosted woff2 files."""
    return (
        '@font-face{font-family:"Instrument Sans";'
        f'src:url("{prefix}assets/fonts/instrument-sans-latin.woff2") format("woff2");'
        "font-weight:400 700;font-display:swap}"
        '@font-face{font-family:"Geist Mono";'
        f'src:url("{prefix}assets/fonts/geist-mono-latin.woff2") format("woff2");'
        "font-weight:100 900;font-display:swap}"
        '@font-face{font-family:"Momo Trust Display";'
        f'src:url("{prefix}assets/fonts/momo-trust-display-karto.woff2") format("woff2");'
        "font-weight:400;font-display:swap}"
    )


def render_header(
    current: str | None = None,
    *,
    prefix: str = "",
    extra_right: str = "",
) -> str:
    """Render the shared v3 site header."""
    home_curr = ' aria-current="page"' if current == "home" else ""
    nav_items = (
        ("scenarios", f"{prefix}scenarios.html", "Scenarios"),
        ("docs", f"{prefix}docs/index.html", "Docs"),
        ("try", f"{prefix}try.html", "Try it"),
    )
    nav_links = "".join(
        f'<a href="{href}"{" aria-current=\"page\"" if current == key else ""}>{label}</a>'
        for key, href, label in nav_items
    )
    right = (
        f'<a class="gh" href="{REPO_URL}" target="_blank" rel="noopener" '
        f'aria-label="Karto on GitHub">{GH_MARK_SVG}</a>'
    )
    if extra_right:
        right = f'<div class="header-right">{right}{extra_right}</div>'
    return (
        '<header class="site">'
        f'<a class="wordmark" href="{prefix}index.html"{home_curr}>{LOGO_OPTION_3_SVG}Karto</a>'
        f'<nav class="site-nav" aria-label="Site">{nav_links}</nav>'
        f"{right}"
        "</header>"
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


# Lucide icon paths (ISC licence), matching design-options/src/shared.mjs.
_LUCIDE_PATHS: dict[str, str] = {
    "Alert": '<path d="M10.268 21a2 2 0 0 0 3.464 0"/><path d="M3.262 15.326A1 1 0 0 0 4 17h16a1 1 0 0 0 .74-1.673C19.41 13.956 18 12.499 18 8A6 6 0 0 0 6 8c0 4.499-1.411 5.956-2.738 7.326"/>',
    "Pod": '<path d="M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/><path d="m3.3 7 8.7 5 8.7-5"/><path d="M12 22V12"/>',
    "ImageTag": '<path d="M12.586 2.586A2 2 0 0 0 11.172 2H4a2 2 0 0 0-2 2v7.172a2 2 0 0 0 .586 1.414l8.704 8.704a2.426 2.426 0 0 0 3.42 0l6.58-6.58a2.426 2.426 0 0 0 0-3.42z"/><circle cx="7.5" cy="7.5" r=".5" fill="currentColor"/>',
    "Commit": '<circle cx="12" cy="12" r="3"/><line x1="3" x2="9" y1="12" y2="12"/><line x1="15" x2="21" y1="12" y2="12"/>',
    "PullRequest": '<circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7"/><line x1="6" x2="6" y1="9" y2="21"/>',
    "Stage": '<path d="M12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83Z"/><path d="m22 17.65-9.17 4.16a2 2 0 0 1-1.66 0L2 17.65"/><path d="m22 12.65-9.17 4.16a2 2 0 0 1-1.66 0L2 12.65"/>',
    "Application": '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="M10 4v4"/><path d="M2 8h20"/><path d="M6 4v4"/>',
    "Certificate": '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/><path d="m9 12 2 2 4-4"/>',
    "Ingress": '<circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20"/><path d="M2 12h20"/>',
    "record": '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="1"/>',
    "check": '<path d="M20 6 9 17l-5-5"/>',
    "arrow": '<path d="M5 12h14"/><path d="m12 5 7 7-7 7"/>',
    "chev": '<path d="m9 18 6-6-6-6"/>',
    "gap": '<path d="M10.1 2.182a10 10 0 0 1 3.8 0"/><path d="M13.9 21.818a10 10 0 0 1-3.8 0"/><path d="M17.609 3.721a10 10 0 0 1 2.69 2.7"/><path d="M2.182 13.9a10 10 0 0 1 0-3.8"/><path d="M20.279 17.609a10 10 0 0 1-2.7 2.69"/><path d="M21.818 10.1a10 10 0 0 1 0 3.8"/><path d="M3.721 6.391a10 10 0 0 1 2.7-2.69"/><path d="M6.391 20.279a10 10 0 0 1-2.69-2.7"/>',
}


def lucide_icon(name: str, cls: str = "i") -> str:
    """Render an inline Lucide SVG icon."""
    path = _LUCIDE_PATHS.get(name, _LUCIDE_PATHS["record"])
    return (
        f'<svg class="{html.escape(cls, quote=True)}" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
        f'stroke-linejoin="round" aria-hidden="true" focusable="false">{path}</svg>'
    )


def render_v3_featured_card(
    *,
    sid: str,
    number: str,
    title: str,
    question: str,
    labels: list[str],
    short_sha: str,
) -> str:
    """Render a v3 featured scenario card for the landing page."""
    esc_sid = html.escape(sid, quote=True)
    if short_sha:
        vtitle = (
            f"Saved subgraph digest matches the recorded ledger "
            f"(sha256 {html.escape(short_sha)}). "
            "Does not mean a complete path or a proven cause."
        )
        badge = f'<span class="vb" title="{vtitle}">{lucide_icon("check")}Verified</span>'
    else:
        badge = ""

    if labels:
        chips = [f'<li class="chip">{lucide_icon(lbl)}{html.escape(lbl)}</li>' for lbl in labels]
        sep = f'<li class="arr" aria-hidden="true">{lucide_icon("chev")}</li>'
        path_html = f'<ol class="path" aria-label="Recorded record path">{sep.join(chips)}</ol>'
    else:
        path_html = f'<p class="path path-none">{lucide_icon("gap")}<span>No record path recorded</span></p>'

    href = f"replay.html?scenario&#61;{esc_sid}"
    return (
        f'<article class="card" data-scenario="{esc_sid}">\n'
        f'  <div class="card-head"><span class="card-num">{html.escape(number)}</span>{badge}</div>\n'
        f'  <h3 class="card-title">{html.escape(title)}</h3>\n'
        f'  <p class="card-q">{html.escape(question)}</p>\n'
        f"  {path_html}\n"
        f'  <div class="card-foot"><a class="btn btn-primary btn-sm" href="{href}">Open replay {lucide_icon("arrow")}</a></div>\n'
        "</article>"
    )



# --- Three-way colour theme (light / dark / neo) and the slim site footer ---

THEME_KEY = "karto-color-scheme"

# Dark tokens follow the v3 dark hero skin (v3anim.mjs `dark`); neo is the light
# page with the TEAL accents from v3page.mjs. The extra names at the end of the
# dark block cover the try page's own tokens.
THEME_TOKENS_CSS = (
    ':root[data-theme="dark"]{color-scheme:dark;'
    "--bg:#050505;--panel:#0e1415;--panel-2:#1a1b1f;--ink:#ededee;"
    "--muted:#a6a9b0;--soft:#8d919a;--line:#26282d;--line-strong:#3a3c42;"
    "--chip:#1e1f23;--accent:#f08a59;--accent-hover:#f5a47c;--accent-tint:#2b1910;"
    "--on-accent:#111214;--btn:#ededee;--btn-hover:#d4d4d8;--btn-on:#111214;"
    "--focus:#f08a59;--pos:#7fd18b;--pos-bg:#13261a;--part:#e5b45c;--part-bg:#2a2111;"
    "--neg:#f97066;--inv:#1a1b1f;--inv-ink:#f4f4f5;--inv-line:#2f3136;--code:#050506;"
    "--lg-ink:#ededee;--lg-acc:#f08a59;--foot-acc:#f08a59;--foot-acc-hover:#f5a47c;"
    "--path:#7fd18b;--join:#e5b45c;--danger:#f97066;--path-bg:#13261a;"
    "--warn-bg:#2a2111;--code-bg:#1a1b1f}"
    ':root[data-theme="neo"]{'
    "--accent:#0a6190;--accent-hover:#084d73;--accent-tint:#e4f7f9;--focus:#0a6190;"
    "--foot-acc:#8fe3e8;--foot-acc-hover:#c3f8fb;--lg-acc:#0a6190}"
)

_ICON_SUN = (
    '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2m-7.07-15.07 1.41 1.41'
    'm11.32 11.32 1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>'
)
_ICON_MOON = '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>'
# Neutral graph glyph, not the Neo4j logo (trademark): swap it here if permission is granted.
_ICON_GRAPH = (
    '<circle cx="12" cy="6" r="2.5"/><circle cx="6" cy="17" r="2.5"/>'
    '<circle cx="18" cy="17" r="2.5"/><path d="M10.8 8.2 7.2 14.8M13.2 8.2l3.6 6.6M8.5 17h7"/>'
)


def _theme_button(theme: str, label: str, icon: str) -> str:
    on = theme == "light"
    return (
        f'<button type="button" role="radio" aria-checked="{str(on).lower()}" '
        f'aria-label="{label}" title="{label}" data-theme-set="{theme}" '
        f'tabindex="{0 if on else -1}"><svg viewBox="0 0 24 24" aria-hidden="true" '
        f'focusable="false">{icon}</svg></button>'
    )


def _theme_switch(label: str, cls: str) -> str:
    return (
        f'<div class="{cls}" role="radiogroup" aria-label="{label}" data-theme-switch>'
        + _theme_button("light", "Light theme", _ICON_SUN)
        + _theme_button("dark", "Dark theme", _ICON_MOON)
        + _theme_button("neo", "Neo4j theme", _ICON_GRAPH)
        + "</div>"
    )


# Header copy, right after the GitHub icon. Shipped as-is in viewer_page.html
# too (served live); a test keeps the copies equal.
THEME_SWITCH_HTML = _theme_switch("Colour theme", "tsw tsw-h")
THEME_SWITCH_FOOTER_HTML = _theme_switch("Colour theme (footer)", "tsw")

# Runs in <head> before paint. Without JS the markup's data-theme="light" stays
# and data-tsw is never set, so the switch stays hidden.
THEME_BOOT_JS = (
    "<script>(function(){var d=document.documentElement,t=null;"
    f'try{{t=localStorage.getItem("{THEME_KEY}")}}catch(e){{}}'
    'if(t!=="light"&&t!=="dark"&&t!=="neo")t=window.matchMedia&&'
    'matchMedia("(prefers-color-scheme: dark)").matches?"dark":"light";'
    'd.setAttribute("data-theme",t);d.setAttribute("data-tsw","")})();</script>'
)

# Binds every switch on the page; on the landing it also swaps the hero skin.
THEME_SWITCH_JS = (
    "<script>(function(){"
    f'var KEY="{THEME_KEY}",ALL=["light","dark","neo"],d=document.documentElement,chosen=null,'
    'mq=window.matchMedia?matchMedia("(prefers-color-scheme: dark)"):null;'
    "function stored(){try{var v=localStorage.getItem(KEY);return ALL.indexOf(v)>=0?v:null}catch(e){return null}}"
    'function preferred(){return stored()||chosen||(mq&&mq.matches?"dark":"light")}'
    'function apply(t){d.setAttribute("data-theme",t);'
    'var k=document.getElementById("kstack");'
    'if(k){k.classList.remove("sk-light","sk-dark","sk-neo");k.classList.add("sk-"+t)}'
    'document.querySelectorAll("[data-theme-switch] [data-theme-set]").forEach(function(b){'
    'var on=b.getAttribute("data-theme-set")===t;b.setAttribute("aria-checked",String(on));b.tabIndex=on?0:-1})}'
    "function choose(t){chosen=t;try{localStorage.setItem(KEY,t)}catch(e){}apply(t)}"
    'document.querySelectorAll("[data-theme-switch]").forEach(function(g){'
    'g.addEventListener("click",function(e){var b=e.target.closest("[data-theme-set]");'
    'if(b)choose(b.getAttribute("data-theme-set"))});'
    'g.addEventListener("keydown",function(e){'
    "var s={ArrowRight:1,ArrowDown:1,ArrowLeft:-1,ArrowUp:-1}[e.key];if(!s)return;e.preventDefault();"
    'var bs=[].slice.call(g.querySelectorAll("[data-theme-set]")),i=Math.max(0,bs.indexOf(document.activeElement)),'
    'n=bs[(i+s+bs.length)%bs.length];choose(n.getAttribute("data-theme-set"));n.focus()})});'
    "apply(preferred());"
    'if(mq&&mq.addEventListener)mq.addEventListener("change",function(){apply(preferred())});'
    'window.addEventListener("storage",function(e){if(e.key===KEY||e.key===null)apply(preferred())})'
    "})();</script>"
)

SITE_CHROME_CSS = (
    ".tsw{display:inline-flex;gap:2px;padding:3px;border:1px solid var(--line);"
    "border-radius:999px;background:var(--panel)}"
    "html:not([data-tsw]) .tsw{display:none}"
    ".tsw button{display:grid;place-items:center;width:34px;height:30px;padding:0;border:0;"
    "border-radius:999px;background:transparent;color:var(--muted);cursor:pointer}"
    ".tsw button:hover{color:var(--ink)}"
    '.tsw button[aria-checked="true"]{background:var(--chip);color:var(--ink)}'
    ".tsw button:focus-visible{outline:2px solid var(--focus,var(--accent));outline-offset:1px}"
    ".tsw svg{width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:2;"
    "stroke-linecap:round;stroke-linejoin:round}"
    # Header copy: as tall as the GitHub icon button next to it.
    ".tsw-h{box-sizing:border-box;height:40px;padding:2px;flex:none}"
    ".tsw-h button{width:30px;height:auto}"
    ".sitefoot{max-width:none;margin:72px 0 0;padding:0;border-top:1px solid var(--line);"
    "color:var(--muted);background:var(--bg)}"
    ".sf-in{max-width:1320px;margin:0 auto;padding:12px var(--m,16px);display:flex;"
    "align-items:center;justify-content:space-between;gap:10px 24px;flex-wrap:wrap;"
    "font:400 12.5px/1.4 var(--mono)}"
    ".sf-in p{margin:0}"
    ".sf-in p a{color:inherit;text-underline-offset:3px}.sf-in p a:hover{color:var(--ink)}"
    ".sf-r{display:flex;align-items:center;gap:10px}"
    ".sitefoot .gh{display:grid;place-items:center;width:36px;height:36px;margin:0;"
    "border-radius:999px;color:var(--ink)}"
    ".sitefoot .gh:hover{background:var(--chip)}"
    ".sitefoot .ghm{width:20px;height:20px;display:block}"
)


def render_footer(*, switch: bool = True) -> str:
    """Slim footer: copyright and licence left; GitHub mark and theme switch right."""
    return (
        '<footer class="sitefoot"><div class="sf-in">'
        f'<p>© 2026 Karto · <a href="{REPO_URL}/blob/main/LICENSE" target="_blank" '
        'rel="noopener">Apache-2.0</a></p><div class="sf-r">'
        f'<a class="gh" href="{REPO_URL}" target="_blank" rel="noopener" '
        f'aria-label="Karto on GitHub">{GH_MARK_SVG}</a>'
        f'{THEME_SWITCH_FOOTER_HTML if switch else ""}</div></div></footer>'
    )


# Phones: the header row has no room for it, the footer copy stays.
_HEADER_SWITCH_NARROW_CSS = "@media (max-width:499px){.site .tsw-h{display:none}}"


def add_site_chrome(page: str) -> str:
    """Add the theme tokens, boot script, header and footer switches, and the
    switch script to a page."""
    head = (
        f"{THEME_BOOT_JS}<style>{THEME_TOKENS_CSS}{SITE_CHROME_CSS}"
        f"{_HEADER_SWITCH_NARROW_CSS}</style>\n</head>"
    )
    tail = f"{render_footer()}\n{THEME_SWITCH_JS}\n</body>"
    before, sep, after = page.rpartition("</body>")
    hdr = before.find('<header class="site">')
    gh = before.find('<a class="gh"', hdr)
    gh_end = before.find("</a>", gh)
    if not sep or "</head>" not in before or min(hdr, gh, gh_end) < 0:
        raise ValueError("page has no </head>, </body> or site header GitHub link")
    gh_end += len("</a>")
    before = before[:gh_end] + THEME_SWITCH_HTML + before[gh_end:]
    return before.replace("</head>", head, 1) + tail + after
