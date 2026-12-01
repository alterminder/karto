"""The optional ``when`` filter: one tool, several mapping variants.

A variant matches a record on exact string equality of top-level record fields
(kind, apiVersion, ...). The first matching variant maps the record; a record
no variant matches is not mapped. Existing mappings without ``when`` behave
exactly as before (the whole existing suite covers that; one explicit test
here).
"""

from __future__ import annotations

import pytest

from karto.graph import SessionGraph
from karto.mapper import Mapper, MappingError, load_mappings

CALL_TIME = "2026-11-17T12:00:00Z"

VARIANTS = """
server: things
tools:
  resources_get:
    - when:
        kind: Alpha
        apiVersion: a/v1
      each: "$"
      node: Pod
      key: name
    - when:
        kind: Beta
        apiVersion: b/v1
      each: "$"
      node: ImageTag
      key: name
"""

LIST_VARIANTS = """
server: things
tools:
  resources_list:
    - when:
        kind: Alpha
      source: text
      each: "$[*]"
      node: Pod
      key: name
    - when:
        kind: Beta
      source: text
      each: "$[*]"
      node: ImageTag
      key: name
"""

NO_WHEN = """
server: things
tools:
  resources_get:
    each: "$"
    node: Pod
    key: name
"""


def _mapper(tmp_path, text):
    (tmp_path / "things.yaml").write_text(text.strip() + "\n", encoding="utf-8")
    graph = SessionGraph()
    mapper = Mapper(graph, load_mappings(tmp_path))
    return graph, mapper


def _map(mapper, payload, tool="resources_get"):
    return mapper.map_call(
        "things", tool, payload, call_id="c1", called_at=CALL_TIME
    )


def _keys(graph, label):
    return graph.node_keys(label)


def test_matching_variant_maps_the_record(tmp_path):
    graph, mapper = _mapper(tmp_path, VARIANTS)
    try:
        result = _map(mapper, {"kind": "Beta", "apiVersion": "b/v1", "name": "x1"})
        assert _keys(graph, "ImageTag") == ["x1"]
        assert _keys(graph, "Pod") == []
        assert result.nodes == [("ImageTag", "x1")]
    finally:
        graph.close()


def test_no_matching_variant_maps_nothing(tmp_path):
    graph, mapper = _mapper(tmp_path, VARIANTS)
    try:
        result = _map(mapper, {"kind": "Gamma", "apiVersion": "g/v1", "name": "x1"})
        assert result.nodes == []
        assert not result.tool_call_written
        assert _keys(graph, "Pod") == [] and _keys(graph, "Commit") == []
    finally:
        graph.close()


def test_several_variants_map_their_own_records_in_one_call(tmp_path):
    graph, mapper = _mapper(tmp_path, LIST_VARIANTS)
    try:
        result = _map(
            mapper,
            [
                {"kind": "Alpha", "name": "p1"},
                {"kind": "Gamma", "name": "g1"},
                {"kind": "Beta", "name": "c1"},
            ],
            tool="resources_list",
        )
        assert _keys(graph, "Pod") == ["p1"]
        assert _keys(graph, "ImageTag") == ["c1"]
        assert ("Pod", "p1") in result.nodes and ("ImageTag", "c1") in result.nodes
    finally:
        graph.close()


def test_first_matching_variant_wins(tmp_path):
    text = """
server: things
tools:
  resources_get:
    - when:
        kind: Alpha
      each: "$"
      node: Pod
      key: name
    - when:
        kind: Alpha
      each: "$"
      node: Commit
      key: name
"""
    graph, mapper = _mapper(tmp_path, text)
    try:
        _map(mapper, {"kind": "Alpha", "name": "x1"})
        assert _keys(graph, "Pod") == ["x1"]
        assert _keys(graph, "Commit") == []
    finally:
        graph.close()


def test_mapping_without_when_behaves_as_before(tmp_path):
    graph, mapper = _mapper(tmp_path, NO_WHEN)
    try:
        result = _map(mapper, {"kind": "Anything", "name": "x1"})
        assert _keys(graph, "Pod") == ["x1"]
        assert result.tool_call_written
    finally:
        graph.close()


def test_when_on_a_single_mapping_selects_or_skips(tmp_path):
    text = """
server: things
tools:
  resources_get:
    when:
      kind: Alpha
    each: "$"
    node: Pod
    key: name
"""
    graph, mapper = _mapper(tmp_path, text)
    try:
        _map(mapper, {"kind": "Alpha", "name": "x1"})
        assert _keys(graph, "Pod") == ["x1"]
    finally:
        graph.close()
    (tmp_path / "other").mkdir()
    graph, mapper = _mapper(tmp_path / "other", text)
    try:
        _map(mapper, {"kind": "Beta", "name": "x2"})
        assert _keys(graph, "Pod") == []
    finally:
        graph.close()


@pytest.mark.parametrize(
    "body, message",
    [
        ("when: [kind, Alpha]", "non-empty mapping"),
        ("when: {}", "non-empty mapping"),
        ("when:", "non-empty mapping"),
        ("when: null", "non-empty mapping"),
        ("when:\n        kind: 7", "non-empty strings"),
        ("when:\n        7: Alpha", "non-empty strings"),
        ("when:\n        kind: ''", "non-empty strings"),
        ('when: {"kind[": Alpha}', "invalid path"),
        ('when: {"kind | nonexistent": Alpha}', "unknown transform"),
    ],
)
def test_invalid_when_fails_at_load(tmp_path, body, message):
    text = f"""
server: things
tools:
  resources_get:
    {body}
    each: "$"
    node: Pod
    key: name
"""
    (tmp_path / "things.yaml").write_text(text.strip() + "\n", encoding="utf-8")
    with pytest.raises(MappingError, match=message):
        load_mappings(tmp_path)


def test_variants_must_share_source_and_each(tmp_path):
    text = """
server: things
tools:
  resources_get:
    - when:
        kind: Alpha
      each: "$"
      node: Pod
      key: name
    - when:
        kind: Beta
      each: "$[*]"
      node: Commit
      key: name
"""
    (tmp_path / "things.yaml").write_text(text.strip() + "\n", encoding="utf-8")
    with pytest.raises(MappingError, match="share source and each"):
        load_mappings(tmp_path)


def test_empty_variant_list_fails_at_load(tmp_path):
    text = """
server: things
tools:
  resources_get: []
"""
    (tmp_path / "things.yaml").write_text(text.strip() + "\n", encoding="utf-8")
    with pytest.raises(MappingError, match="at least one mapping"):
        load_mappings(tmp_path)
