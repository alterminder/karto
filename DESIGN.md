---
version: alpha
name: Karto viewer
description: Design language of the Karto session graph viewer (src/karto/viewer_page.html), light theme values.
colors:
  bg: "#f7f7f5"
  panel: "#ffffff"
  graph-canvas: "#fafafa"
  ink: "#1a1a18"
  muted: "#5c5c58"
  line: "#1a1a182e"
  line-strong: "#1a1a184c"
  field-line: "#1a1a1885"
  chip: "#1a1a180f"
  edge: "#919190"
  obs: "#c3c3c3"
  path: "#267348"
  wire-path: "#e2500e"
  wire-label: "#c8450b"
  join: "#846008"
  accent: "#3564c1"
  danger: "#b00020"
  c-alert: "#b00020"
  c-pod: "#3b6fd6"
  c-imagetag: "#0e8f8f"
  c-commit: "#8a4fbf"
  c-pullrequest: "#2e8b57"
  c-event: "#b8860b"
  c-toolcall: "#777777"
  c-freight: "#a0522d"
  c-stage: "#c2185b"
  c-application: "#5a7d9a"
typography:
  sans:
    fontFamily: Instrument Sans
  mono:
    fontFamily: Geist Mono
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.panel}"
  edge-label-on-path:
    backgroundColor: "{colors.wire-label}"
    textColor: "#ffffff"
---

## Overview

The viewer shows the graph an agent's MCP tool calls built, and the path that answers its question. It is an evidence tool: neutral paper and ink, with colour reserved for record types and for the answer path.

## Colors

Neutrals derive from `ink`: `line`, `line-strong`, `field-line` and `chip` are `ink` at fixed alpha, so they read on `bg`, `panel` and the graph canvas alike. Add a new neutral as another `ink` alpha, not as a solid grey.

Orange is Karto's brand colour (karto.im uses it as its accent). In the viewer it marks the answer path only: `wire-path` strokes the on-path edges and `wire-label` fills their labels. Do not use it for buttons, focus or decoration.

`accent` marks focus, the current replay step, pressed toggles and the one primary button. `path` means found or before, `join` means a reviewed join rule or truncation, `danger` means an error or a missing record.

Each node kind keeps its own `c-*` colour in both themes: the stroke is the colour, the fill is that colour mixed into the node background (11% light, 16% dark).

Text and its background meet 4.5:1 in both themes, including status tags drawn on a tint of their own colour. Field edges and toggle tracks use `field-line`, which meets 3:1 against `panel` and `bg`; `line` is for dividers and card edges only.

## Themes

The viewer ships light, dark and Neo themes, switched by `data-theme` on the root. Tokens not listed keep their light value or recompute from `ink`.

| Token | Light | Dark |
| --- | --- | --- |
| bg | #f7f7f5 | #050505 |
| panel | #ffffff | #0e1415 |
| graph-canvas | #fafafa | #0b0b0c |
| ink | #1a1a18 | #e8e8e6 |
| muted | #5c5c58 | #9a9a98 |
| edge | #919190 | #777a79 |
| obs | #c3c3c3 | #474b4b |
| path | #267348 | #4f9e72 |
| wire-path (outside the graph) | #e2500e | #ff6a2b |
| wire-path (inside the graph) | #e2500e | #e2500e |
| join | #846008 | #b8860b |
| accent | #3564c1 | #5c87dd |
| danger | #b00020 | #d0697b |

The Neo theme changes only `accent`, to #0a6190.

## Typography

`sans` sets all interface text; `mono` sets tool names, arguments, paths, SHAs and code blocks. Use the `mono` token for any monospace text rather than a system monospace stack.

Graph text is never smaller than 12px. The graph draws at its natural size and is never scaled down; a narrow window scrolls the graph box instead.
