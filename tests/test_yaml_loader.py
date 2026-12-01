"""load_yaml: one safe parser per process; see the contract on load_yaml."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from karto import mapper
from karto.mapper import load_yaml, parse_payload

ROOT = Path(__file__).resolve().parents[1]
LOADERS = [yaml.SafeLoader] + ([yaml.CSafeLoader] if yaml.__with_libyaml__ else [])
needs_libyaml = pytest.mark.skipif(not yaml.__with_libyaml__, reason="libyaml not installed")

# Block-style inputs in the form sigs.k8s.io/yaml emits, where YAML 1.1
# resolution could plausibly differ between the parsers.
BLOCK_CASES = [
    "a: 2026-11-15T10:02:50Z\nb: 2026-11-15\nc: '2026-11-15'",
    "a: yes\nb: no\nc: on\nd: off\ne: Y\nf: NO",
    "a: 1\na: 2",
    "a: 0o17\nb: 017\nc: 0x1F\nd: 1_000\ne: .inf\nf: 3:25:45\ng: ~",
    "x: &x\n  a: 1\ny:\n  <<: *x\n  b: 2",
    # The block form of the flow counterexample below: identical.
    "- metadata:\n    name: checkout\n    namespace: shop\n  status:\n    startTime:\n",
]

# Known parser differences outside the contract, pinned exactly so a pyyaml or
# libyaml change that makes them agree, or diverge further, fails here.
# (SafeLoader outcome, CSafeLoader outcome); an exception class means it raises.
DIFFERENCES = {
    "bare-tag": ("x: !", {"x": None}, {"x": ""}),
    "flow-seq-empty-value": ("[x:]", [{"x": None}], yaml.scanner.ScannerError),
    "flow-map-empty-value": (
        "status: {startTime:}", {"status": {"startTime": None}}, yaml.scanner.ScannerError
    ),
    "tab-separator": ("a:\tb", yaml.scanner.ScannerError, {"a": "b"}),
    "tab-in-flow": ("{a: 1,\tb: 2}", yaml.scanner.ScannerError, {"a": 1, "b": 2}),
    "tab-trailing": ("a: b\t\n", yaml.scanner.ScannerError, {"a": "b"}),
    # libyaml 0.2.6 (pyyaml 6.0.4 wheels) caps the C parser's nesting depth,
    # so both parsers now refuse this input, with different exceptions.
    "deep-nesting": (
        "a:\n" + "".join(" " * (i + 1) + "b:\n" for i in range(2000)) + " " * 2002 + "c",
        RecursionError,
        yaml.scanner.ScannerError,
    ),
}


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _contract_inputs():
    for path in sorted(ROOT.glob("*.yaml")) + sorted((ROOT / "mappings").glob("*.yaml")):
        yield path.name, path.read_bytes()
    for path in sorted((ROOT / "fixtures").rglob("*.json")):
        for i, text in enumerate(_strings(json.loads(path.read_text(encoding="utf-8")))):
            yield f"{path.relative_to(ROOT)}[{i}]", text
    for i, text in enumerate(BLOCK_CASES):
        yield f"block[{i}]", text


def _outcome(text, loader):
    try:
        return "ok", yaml.load(text, Loader=loader)
    except yaml.YAMLError:
        return "error", None


def test_one_parser_per_process():
    expected = yaml.CSafeLoader if yaml.__with_libyaml__ else yaml.SafeLoader
    assert mapper._LOADER is expected


def test_pure_python_fallback_warns_once_at_import():
    code = (
        "import yaml; yaml.__with_libyaml__ = False; "
        "import karto.mapper as m; print(m._LOADER.__name__)"
    )
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "SafeLoader"
    assert run.stderr.count("pure-Python SafeLoader") == 1


@needs_libyaml
def test_parsers_agree_on_every_fixture_mapping_and_block_case():
    checked = 0
    for name, text in _contract_inputs():
        assert _outcome(text, yaml.CSafeLoader) == _outcome(text, yaml.SafeLoader), name
        checked += 1
    assert checked > 20


@needs_libyaml
@pytest.mark.parametrize("name", DIFFERENCES)
def test_documented_parser_differences(name):
    text, *expected = DIFFERENCES[name]
    for loader, want in zip((yaml.SafeLoader, yaml.CSafeLoader), expected):
        if isinstance(want, type) and issubclass(want, BaseException):
            with pytest.raises(want):
                yaml.load(text, Loader=loader)
        elif isinstance(want, type):
            assert isinstance(yaml.load(text, Loader=loader), want), loader.__name__
        else:
            assert yaml.load(text, Loader=loader) == want, loader.__name__


@pytest.mark.parametrize("loader", LOADERS, ids=lambda loader: loader.__name__)
@pytest.mark.parametrize(
    "text",
    [
        "!!python/object/apply:os.system ['true']",
        "!!python/name:os.system",
        "a: !!python/object/new:subprocess.Popen [['true']]",
    ],
)
def test_unsafe_tags_are_rejected(monkeypatch, loader, text):
    monkeypatch.setattr(mapper, "_LOADER", loader)
    with pytest.raises(yaml.constructor.ConstructorError):
        load_yaml(text)
    assert parse_payload(text) == text
