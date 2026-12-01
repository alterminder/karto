"""Write docs/site/cli.md from the `karto` argument parser.

Run: uv run python scripts/gen_cli_reference.py
tests/test_cli_reference.py fails when the page is out of date.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "site" / "cli.md"

HEADER = """# CLI reference

**Which commands does the `karto` CLI have, and which options do they take?**

Each section below is the `--help` output of one command. This page is generated from the CLI source. To update it, run `uv run python scripts/gen_cli_reference.py`.

| Command | What it does |
| --- | --- |
"""


def _subcommands(parser: argparse.ArgumentParser) -> list[tuple[str, argparse.ArgumentParser, str]]:
    found = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            helps = {a.dest: a.help or "" for a in action._choices_actions}
            for name, sub in action.choices.items():
                found.append((name, sub, helps.get(name, "")))
    return found


def render() -> str:
    os.environ["COLUMNS"] = "88"  # argparse wraps help text to the terminal width
    from karto.cli import build_parser

    parser = build_parser()
    commands = _subcommands(parser)
    rows = "".join(f"| [`karto {name}`](#karto-{name}) | {text} |\n" for name, _, text in commands)
    sections = []
    for name, sub, _ in commands:
        body = sub.format_help().rstrip()
        sections.append(f"## karto {name}\n\n```text\n{body}\n```\n")
        for child, child_parser, _ in _subcommands(sub):
            child_body = child_parser.format_help().rstrip()
            sections.append(f"### karto {name} {child}\n\n```text\n{child_body}\n```\n")
    return HEADER + rows + "\n" + "\n".join(sections)


if __name__ == "__main__":
    OUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)}")
    sys.exit(0)
