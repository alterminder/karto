from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from karto.cli import main

ROOT = Path(__file__).resolve().parents[1]


def test_shipped_mappings_are_clean():
    result = subprocess.run(
        [sys.executable, "-m", "karto.cli", "check-mappings", str(ROOT / "mappings")],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "" and result.stderr == ""


def test_reports_unproduced_types_endpoints_and_unextracted_join_fields(tmp_path, capsys):
    path = tmp_path / "broken.yaml"
    path.write_text(
        "server: sample\n"
        "types:\n"
        "  Orphan: {key: name}\n"
        "tools:\n"
        "  read:\n"
        "    node: Pod\n"
        "    key: [namespace, name]\n"
        "    props: {name: name}\n"
        "joins:\n"
        "  - from: Pod.namespace+name\n"
        "    to: Orphan.name\n"
        "    edge: REFERENCES\n"
    )
    assert main(["check-mappings", str(path)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        f"{path}:3: node type 'Orphan' has no producer",
        f"{path}:10: join key field 'Pod.namespace' is not extracted by any mapping",
        f"{path}:11: join endpoint type 'Orphan' has no producer",
    ]


def test_combines_explicit_files_and_directories_with_real_node_properties(tmp_path, capsys):
    producers = tmp_path / "producers"
    producers.mkdir()
    (producers / "pod.yml").write_text(
        "server: kubernetes\n"
        "types:\n"
        "  Observation: {key: name, time_meaning: observed_at}\n"
        "tools:\n"
        "  read:\n"
        "    node: Pod\n"
        "    key: name\n"
        "    props: {name: name, names: names}\n"
        "    root_props: {namespace: namespace}\n"
        "    time: timestamp\n"
        "    edges:\n"
        "      - type: RUNS_IMAGE\n"
        "        to: ImageTag\n"
        "        key: image\n"
        "        props: {tag: image}\n"
        "        time: timestamp\n"
    )
    other = tmp_path / "other.yaml"
    other.write_text(
        "server: github\n"
        "tools:\n"
        "  commits: {node: Commit, key: sha, props: {sha: sha}}\n"
        "  prs: {node: PullRequest, key: number}\n"
        "  read:\n"
        "    - when: {kind: Observation}\n"
        "      node: Observation\n"
        "      key: name\n"
        "      props: {name: name, time: timestamp}\n"
        "joins:\n"
        "  - {from: 'Pod.namespace+names[*]', to: Observation.name, edge: REFERENCES}\n"
        "  - {from: Observation.time_meaning, to: Pod.name, edge: OBSERVED}\n"
        "  - {from: ImageTag.tag, to: Commit.sha}\n"
        "  - {from: Commit.repo, to: PullRequest.repo}\n"
        "  - {from: Pod.time, to: ImageTag.time, edge: SAME_TIME}\n"
        "  - {from: 'Pod.[\"name\"]', to: Observation.name, edge: NAMED}\n"
    )
    assert main(["check-mappings", str(other), str(producers), str(other)]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("body, expected", [
    (
        "tools:\n  read: {node: Pod, key: name}\n  read: {node: Pod, key: other}\n",
        "duplicate rule id 'sample.read'",
    ),
    (
        "tools:\n  read:\n"
        "    - {when: {kind: Pod, apiVersion: v1}, node: Pod, key: name}\n"
        "    - {when: {apiVersion: v1, kind: Pod}, node: Pod, key: other}\n",
        "duplicate rule id 'sample.read' (same variant selector)",
    ),
    (
        "tools:\n  read:\n"
        "    node: Pod\n    key: name\n    edges:\n"
        "      - {type: RUNS_IMAGE, to: ImageTag, key: image}\n"
        "      - {type: RUNS_IMAGE, to: ImageTag, key: image}\n",
        "duplicate edge id 'sample.read:RUNS_IMAGE -> ImageTag'",
    ),
    (
        "tools:\n  read:\n"
        "    - &variant {when: {kind: Pod}, node: Pod, key: name}\n"
        "    - *variant\n",
        "duplicate rule id 'sample.read' (same variant selector)",
    ),
    (
        "tools:\n  read:\n"
        "    node: Pod\n    key: name\n    edges:\n"
        "      - &edge {type: RUNS_IMAGE, to: ImageTag, key: image}\n"
        "      - *edge\n",
        "duplicate edge id 'sample.read:RUNS_IMAGE -> ImageTag'",
    ),
    (
        "tools:\n  read: {node: Pod, key: name, props: {name: name}}\n"
        "joins:\n"
        "  - &join {from: Pod.name, to: Pod.name, edge: RELATED}\n"
        "  - *join\n",
        "duplicate join rule id 'Pod.name -> Pod.name' (RELATED)",
    ),
    (
        "tools:\n  read: {node: Pod, key: name, props: {name: name}}\n"
        "joins:\n"
        "  - {from: Pod.name, to: Pod.name, edge: RELATED}\n"
        "  - {from: Pod.name, to: Pod.name, edge: RELATED}\n",
        "duplicate join rule id 'Pod.name -> Pod.name' (RELATED)",
    ),
])
def test_reports_duplicate_rule_and_edge_identities(tmp_path, capsys, body, expected):
    path = tmp_path / "duplicates.yaml"
    path.write_text("server: sample\n" + body)
    assert main(["check-mappings", str(path)]) == 1
    output = capsys.readouterr().out.splitlines()
    assert len(output) == 1
    assert output[0].startswith(f"{path}:{len(body.splitlines()) + 1}: {expected}")


@pytest.mark.parametrize("keys", [("yes", "true"), ("1", "true"), ("null", "~")])
def test_yaml_resolved_tool_keys_cannot_silently_collide(tmp_path, capsys, keys):
    path = tmp_path / "resolved-keys.yaml"
    path.write_text(
        "server: sample\ntools:\n"
        f"  {keys[0]}: {{node: Pod, key: name}}\n"
        f"  {keys[1]}: {{node: Pod, key: other}}\n"
    )
    assert main(["check-mappings", str(path)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        f"{path}:3: mapping keys must be strings; quote {keys[0]!r}",
        f"{path}:4: mapping keys must be strings; quote {keys[1]!r}",
    ]


def test_quoted_yaml_boolean_tool_names_remain_distinct(tmp_path, capsys):
    path = tmp_path / "quoted-keys.yaml"
    path.write_text(
        "server: sample\ntools:\n"
        "  'yes': {node: Pod, key: name}\n"
        "  'true': {node: Pod, key: other}\n"
    )
    assert main(["check-mappings", str(path)]) == 0
    assert capsys.readouterr().out == ""


def test_duplicate_identities_are_checked_across_files(tmp_path, capsys):
    first = tmp_path / "a.yaml"
    second = tmp_path / "b.yaml"
    first.write_text(
        "server: first\ntools:\n  read: {node: Pod, key: name, props: {name: name}}\n"
        "joins:\n  - {from: Pod.name, to: Pod.name, edge: RELATED}\n"
    )
    second.write_text(
        "server: second\njoins:\n  - {from: Pod.name, to: Pod.name, edge: RELATED}\n"
    )
    assert main(["check-mappings", str(tmp_path)]) == 1
    assert f"{second}:3: duplicate join rule id" in capsys.readouterr().out
    second.write_text("server: first\n")
    assert main(["check-mappings", str(tmp_path)]) == 1
    assert f"{second}:1: duplicate server id 'first'" in capsys.readouterr().out


def test_shared_edge_types_and_distinct_selectors_are_not_duplicate_ids(tmp_path, capsys):
    path = tmp_path / "valid.yaml"
    path.write_text(
        "server: sample\n"
        "tools:\n"
        "  read:\n"
        "    - when: {kind: Pod}\n"
        "      node: Pod\n"
        "      key: name\n"
        "      props: {name: name}\n"
        "      edges:\n"
        "        - {type: RUNS_IMAGE, to: ImageTag, key: first}\n"
        "        - {type: RUNS_IMAGE, to: ImageTag, key: second}\n"
        "    - when: {kind: Event}\n"
        "      node: Event\n"
        "      key: name\n"
        "joins:\n"
        "  - {from: Pod.name, to: Pod.name, edge: RELATED}\n"
        "  - {from: Pod.name, to: Pod.name, edge: DIFFERENT}\n"
        "  - {from: Pod.name, to: Pod.name, edge: RELATED, normalise: [lowercase]}\n"
    )
    assert main(["check-mappings", str(path)]) == 0
    assert capsys.readouterr().out == ""


def test_default_checks_active_config_independently_of_shipped_mappings(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    maps = tmp_path / "custom"
    maps.mkdir()
    path = maps / "custom.yaml"
    path.write_text("server: custom\njoins:\n  - {from: ImageTag.tag, to: Commit.sha}\n")
    (tmp_path / "proxy.yaml").write_text("mappings: custom\n")
    assert main(["check-mappings"]) == 1
    output = capsys.readouterr().out
    assert f"{path}:3: join endpoint type 'ImageTag' has no producer" in output
    assert f"{path}:3: join endpoint type 'Commit' has no producer" in output


@pytest.mark.parametrize("text, line, expected", [
    ("server: sample\ntools: [", 2, "invalid YAML"),
    ("server: sample\ntools: []\n", 2, "tools must be a mapping"),
    ("server: sample\ntools: &tools {read: *tools}\n", 1, "recursive YAML alias"),
    ("!!set {server: null}\n", 1, "file must contain a mapping"),
    ("server: sample\ntools: {? [read, other]: {node: Pod, key: name}}\n", 2,
     "mapping keys must be strings"),
    ("server: sample\ntypes: []\n", 2, "types must be a mapping"),
    ("server: sample\ntools:\n  read: {node: Typo, key: name}\n", 3, "node must be"),
    ("server: sample\njoins:\n  - {from: Pod.name, to: Typo.name, edge: RELATED}\n", 3, "unknown node type"),
])
def test_bad_mapping_input_has_a_source_location(tmp_path, capsys, text, line, expected):
    path = tmp_path / "bad.yaml"
    path.write_text(text)
    assert main(["check-mappings", str(path)]) == 1
    output = capsys.readouterr().out
    assert output.startswith(f"{path}:{line}: ")
    assert expected in output
    assert len(output.splitlines()) == 1


def test_explicit_config_lookup_allows_symlink_without_starting_upstreams(tmp_path, capsys):
    (tmp_path / "maps").mkdir()
    (tmp_path / "maps" / "one.yaml").write_text("server: one\ntools:\n  read: {node: Pod, key: name}\n")
    source = tmp_path / "settings.yaml"
    source.write_text("mappings: maps\nupstreams: not-needed-for-static-checks\n")
    config = tmp_path / "linked.yaml"
    config.symlink_to(source)
    assert main(["check-mappings", "--config", str(config)]) == 0
    assert capsys.readouterr().out == ""


def test_yaml_merges_preserve_properties_without_false_duplicate_errors(tmp_path, capsys):
    path = tmp_path / "merged.yaml"
    path.write_text(
        "server: sample\n"
        "tools:\n"
        "  read: &base\n"
        "    node: Pod\n    key: name\n    props: {name: name}\n"
        "  other:\n    <<: *base\n    key: other_name\n"
        "joins:\n  - {from: Pod.name, to: Pod.name, edge: RELATED}\n"
    )
    assert main(["check-mappings", str(path)]) == 0
    assert capsys.readouterr().out == ""


def test_symlinked_mapping_files_are_refused(tmp_path, capsys):
    source = tmp_path / "source.yaml"
    source.write_text("server: sample\ntools:\n  read: {node: Pod, key: name}\n")
    linked = tmp_path / "linked.yaml"
    linked.symlink_to(source)
    assert main(["check-mappings", str(linked)]) == 1
    assert capsys.readouterr().out.startswith(f"{linked}:1: ")


@pytest.mark.parametrize("missing", [False, True])
def test_empty_or_missing_paths_do_not_pass(tmp_path, capsys, missing):
    path = tmp_path / "missing.yaml" if missing else tmp_path
    assert main(["check-mappings", str(path)]) == 1
    assert capsys.readouterr().out.startswith(f"{path}:1: ")
