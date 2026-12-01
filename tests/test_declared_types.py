"""Cut 4c: a mapping file may declare its own node types in ``types:``.

Declaration validation (bad names, collisions, missing keys), new join edge
types (``edge:``), an OCI registry sample mapped end to end through the
replay stub, draft acceptance and the viewer's rendering of declared types.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastmcp import Client

from karto.config import build_runtime
from karto.drafts import MAX_DRAFT_BYTES, DraftMappings
from karto.graph import SessionGraph
from karto.mapper import Mapper, MappingError, load_mappings
from karto.proxy import ToolCallRecord
from karto.snapshot import session_snapshot
from test_connections import _call, _live, _on_loop, _tile

ROOT = Path(__file__).resolve().parents[1]
DIGEST1 = "sha256:" + "1" * 64
DIGEST2 = "sha256:" + "2" * 64

DECLARATION = """
server: registry
read_tools: [list_tags]
types:
  ImageDigest:
    key: digest
    label: Image digest
    time_meaning: pushed_at
tools:
  list_tags:
    source: text
    each: "$[*]"
    node: ImageDigest
    key: digest
    props:
      digest: digest
joins:
  - from: ImageDigest.digest
    to: ImageTag.tag
    edge: HAS_TAG
"""

REGISTRY = """
server: registry
read_tools: [list_tags, list_digests]
types:
  ImageDigest:
    key: digest
    label: Image digest
    time_meaning: pushed_at
tools:
  list_tags:
    source: text
    each: "$[*]"
    node: ImageTag
    key: [repository, tag]
    props:
      tag: tag
      digest: digest
      repo: repository
    time: pushed_at
    time_meaning: pushed_at
  list_digests:
    source: text
    each: "$[*]"
    node: ImageDigest
    key: digest
    props:
      digest: digest
      repo: repository
    time: pushed_at
joins:
  - from: ImageDigest.digest
    to: ImageTag.digest
    edge: HAS_TAG
"""


def _load(tmp_path, text, name="things.yaml"):
    (tmp_path / name).write_text(text.strip() + "\n", encoding="utf-8")
    return load_mappings(tmp_path)


@pytest.mark.parametrize("old, new, message", [
    ("  ImageDigest:", "  imageDigest:", "CamelCase"),
    ("  ImageDigest:", "  image_digest:", "CamelCase"),
    ("  ImageDigest:", "  Image-Digest:", "CamelCase"),
    ("  ImageDigest:", "  IMAGEDIGEST:", "CamelCase"),
    ("  ImageDigest:", "  Pod:", "collides"),
    ("  ImageDigest:", "  ToolCall:", "collides"),
    ("    key: digest\n", "", "key"),
    ("    key: digest\n", "    key: []\n", "field name"),
    ("    label: Image digest\n", "    display: Image digest\n", "unknown fields"),
    ("    label: Image digest\n", "    label: ''\n", "label"),
])
def test_invalid_type_declarations_fail_at_load(tmp_path, old, new, message):
    with pytest.raises(MappingError, match=message):
        _load(tmp_path, DECLARATION.replace(old, new, 1))


def test_declared_type_registers_in_the_file_type_registry(tmp_path):
    registry = _load(tmp_path, DECLARATION).servers["registry"]
    declared = registry.types["ImageDigest"]
    assert declared.key == ("digest",)
    assert declared.label == "Image digest"
    assert declared.time_meaning == "pushed_at"


def test_key_fields_may_be_a_list(tmp_path):
    text = DECLARATION.replace("    key: digest\n", "    key: [digest, repo]\n", 1)
    registry = _load(tmp_path, text).servers["registry"]
    assert registry.types["ImageDigest"].key == ("digest", "repo")


def test_type_names_collide_across_files(tmp_path):
    other = DECLARATION.replace("server: registry", "server: other")
    _load(tmp_path, DECLARATION)
    (tmp_path / "other.yaml").write_text(other.strip() + "\n", encoding="utf-8")
    with pytest.raises(MappingError, match="already declared"):
        load_mappings(tmp_path)


def _join_mapping(join_line: str) -> str:
    return f"""
server: registry
read_tools: [list_tags]
types:
  ImageDigest:
    key: digest
tools:
  list_tags:
    each: "$"
    node: ImageDigest
    key: digest
joins:
{join_line}
"""


def test_join_edge_types_are_named_explicitly_or_kept_for_built_in_pairs(tmp_path):
    built_in = _load(tmp_path, _join_mapping(
        "  - from: ImageTag.tag\n    to: Commit.sha"
    ))
    assert built_in.servers["registry"].joins[0].edge_type == "BUILT_FROM"
    (tmp_path / "named").mkdir()
    named = _load(tmp_path / "named", _join_mapping(
        "  - from: ImageTag.tag\n    to: Commit.sha\n    edge: TAGGED_AS"
    ))
    assert named.servers["registry"].joins[0].edge_type == "TAGGED_AS"
    (tmp_path / "declared").mkdir()
    declared = _load(tmp_path / "declared", _join_mapping(
        "  - from: ImageDigest.digest\n    to: ImageTag.tag\n    edge: HAS_TAG"
    ))
    assert declared.servers["registry"].joins[0].edge_type == "HAS_TAG"


def test_join_without_an_edge_type_for_a_declared_pair_fails(tmp_path):
    with pytest.raises(MappingError, match="no join edge type"):
        _load(tmp_path, _join_mapping(
            "  - from: ImageDigest.digest\n    to: ImageTag.tag"
        ))


@pytest.mark.parametrize("edge", ["has_tag", "Has_Tag", "hasTag", "7"])
def test_join_edge_names_must_be_uppercase(tmp_path, edge):
    with pytest.raises(MappingError, match="UPPERCASE"):
        _load(tmp_path, _join_mapping(
            f"  - from: ImageDigest.digest\n    to: ImageTag.tag\n    edge: {edge}"
        ))


@pytest.fixture
def registry_runtime(tmp_path):
    directory = tmp_path / "mappings"
    directory.mkdir()
    (directory / "registry.yaml").write_text(REGISTRY.strip() + "\n", encoding="utf-8")
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump({
        "mappings": str(directory),
        "repository": "demo/shop",
        "upstreams": {"registry": {
            "prefix": "registry",
            "command": [sys.executable, str(ROOT / "tests" / "registry_upstream.py")],
        }},
    }))
    runtime = build_runtime(config, evidence_root=tmp_path / "evidence")
    yield runtime
    runtime.close()


def _registry_scenario(runtime, *, fix=True):
    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool("list_tags", {"repository": "demo/shop"})
            await client.call_tool("list_digests", {"repository": "demo/shop"})
            path = (await client.call_tool("graph_path", {
                "start": {"type": "ImageDigest", "key": DIGEST2},
                "end": {"type": "ImageTag", "key": "demo/shop/v1.3.0"},
                "question": "Which tag points at this digest?",
            })).data
            if fix:
                await client.call_tool("fix_scope", {})
            return session_snapshot(runtime)
    return asyncio.run(scenario())


def test_registry_sample_maps_and_joins_declared_types_end_to_end(registry_runtime):
    runtime = registry_runtime
    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool("list_tags", {"repository": "demo/shop"})
            assert runtime.graph.node_keys("ImageTag") == [
                "demo/shop/latest", "demo/shop/v1.2.0", "demo/shop/v1.3.0",
            ]
            await client.call_tool("list_digests", {"repository": "demo/shop"})
            assert runtime.graph.node_keys("ImageDigest") == [DIGEST1, DIGEST2]
            join = runtime.graph.db.execute(
                "MATCH (a:ImageDigest)-[r]->(b:ImageTag) "
                "RETURN a.key AS from_key, b.key AS to_key, "
                "type(r) AS type, properties(r) AS props"
            ).fetchall()
            assert {(row["type"], row["from_key"], row["to_key"]) for row in join} == {
                ("HAS_TAG", DIGEST1, "demo/shop/v1.2.0"),
                ("HAS_TAG", DIGEST2, "demo/shop/v1.3.0"),
                ("HAS_TAG", DIGEST2, "demo/shop/latest"),
            }
            assert all(row["props"]["join_key"] for row in join)
            path = (await client.call_tool("graph_path", {
                "start": {"type": "ImageDigest", "key": DIGEST2},
                "end": {"type": "ImageTag", "key": "demo/shop/v1.3.0"},
                "question": "Which tag points at this digest?",
            })).data
            assert path["found"]
            assert [hop["type"] for hop in path["edges"]] == ["HAS_TAG"]
            assert path["edges"][0]["calls"]
            scope = (await client.call_tool("fix_scope", {})).data
            roles = {node["type"]: node["role"] for node in scope["nodes"]}
            assert roles["ImageDigest"] == "context" and roles["ImageTag"] == "image"
            return session_snapshot(runtime)
    snap = asyncio.run(scenario())
    assert snap["type_labels"] == {"ImageDigest": "Image digest"}
    digest = next(
        node for node in snap["nodes"]
        if node["labels"] == ["ImageDigest"] and node["props"]["key"] == DIGEST1
    )
    assert digest["props"]["time"] == "2026-11-15T10:21:00Z"
    # The declared time meaning fills in where the tool mapping left it open.
    assert digest["props"]["time_meaning"] == "pushed_at"


def test_declared_type_cards_in_browser(registry_runtime, tmp_path):
    from test_viewer_focus import CHROME, _browser_result

    if not CHROME.exists():
        pytest.skip("headless Chrome is not installed")
    snap = _registry_scenario(registry_runtime, fix=False)
    driver = r"""
    setTimeout(() => {
      document.querySelector('#toggle-focus').click();
      const cards = () => [...document.querySelectorAll('#graph .node')];
      const digests = cards().filter(n => n.querySelector('text.type').textContent === 'Image digest');
      const result = {
        columns: [...document.querySelectorAll('.colhead')].map(n => n.textContent),
        digestLabels: digests.map(n => n.querySelector('text.type').textContent),
        digestTimes: digests.map(n => n.querySelector('.source-time').textContent).sort(),
        colors: digests.map(n => getComputedStyle(n.querySelector('rect.body')).stroke),
        tagLabel: cards().find(n => n.dataset.key === 'demo/shop/v1.2.0').querySelector('text.type').textContent,
      };
      const out = document.createElement('pre'); out.id = 'browser-result';
      out.textContent = JSON.stringify(result); document.body.appendChild(out);
    }, 1800);
    """
    result = _browser_result(snap, driver, tmp_path)
    assert result['columns'] == ['ImageTag', 'ImageDigest']
    assert result['digestLabels'] == ['Image digest', 'Image digest']
    assert result['digestTimes'] == ['pushed at 10:21', 'pushed at 10:22']
    # Declared types get one stable colour per name, not the grey fallback.
    assert result['colors'][0] == result['colors'][1]
    assert result['colors'][0] != 'rgb(151, 162, 179)'
    assert result['tagLabel'] == 'ImageTag'


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_declared_type_colour_is_stable_per_name():
    page = (ROOT / "src/karto/viewer_page.html").read_text()
    block = page[page.index("  function typeColor(label)"):page.index("  // -- theme")]
    harness = r"""
    const src = require("fs").readFileSync(0, "utf8");
    const columns = ["Alert", "Event", "Flow", "Policy", "Pod", "Application", "Stage", "Freight", "ImageTag", "Commit", "PullRequest"];
    const typeColor = new Function("COLUMNS", src + "\nreturn typeColor;")(columns);
    console.log(JSON.stringify({
      same: typeColor("ImageDigest") === typeColor("ImageDigest"),
      declared: typeColor("ImageDigest"),
      pod: typeColor("Pod"),
      toolcall: typeColor("ToolCall"),
    }));
    """
    result = subprocess.run(
        ["node", "-e", harness], input=block, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["same"]
    assert out["declared"].startswith("hsl(")
    assert out["declared"] not in (out["pod"], out["toolcall"])
    assert out["pod"] == "var(--c-pod)" and out["toolcall"] == "var(--c-toolcall)"


DRAFT_TYPES = '''server: solo
read_tools: [get_commit]
types:
  ImageManifest:
    key: digest
    label: Image manifest
    time_meaning: pushed_at
tools:
  get_commit:
    node: ImageManifest
    key: digest
    props:
      digest: digest
joins:
  - from: ImageManifest.digest
    to: ImageTag.tag
    edge: HAS_TAG
'''


def _drafts(tmp_path):
    from test_draft_mapping import mappings

    directory = mappings(tmp_path)
    (directory / "extra.yaml").write_text(
        "server: extra\nread_tools: []\ntypes:\n  Blob:\n    key: id\n",
        encoding="utf-8",
    )
    return directory


def test_draft_with_declared_types_validates_dry_runs_and_approves(tmp_path):
    directory = _drafts(tmp_path)
    with _live(tmp_path, seed=(), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            live.runtime._process(ToolCallRecord(
                call_id="1", session_id="test", server="solo", tool="get_commit",
                exposed_name="solo_get_commit", arguments={}, called_at=datetime.now(UTC),
                result={"digest": DIGEST1, "pushed_at": "2026-11-15T10:21:00Z"},
            ))
            async with Client(live.front) as client:
                submitted = await client.call_tool(
                    "draft_mapping", {"server": "solo", "yaml_text": DRAFT_TYPES}
                )
                assert submitted.data["ok"] is True
            status, response = await _call(port, "GET", "/api/connections")
            draft = _tile(response, "solo")["drafts"][0]
            assert draft["validation"]["ok"] is True
            assert draft["dry_run"]["declared_types"] == ["ImageManifest"]
            assert draft["dry_run"]["node_types"] == {"ImageManifest": 1}
            status, response = await _call(
                port, "POST", "/api/connections/drafts/approve",
                {"name": "solo", "draft_id": draft["id"]},
            )
            assert status == 200, response
            written = (directory / "solo.yaml").read_text()
            assert "types:" in written and "ImageManifest:" in written
            assert "HAS_TAG" in written
        _on_loop(viewer, scenario)


@pytest.mark.parametrize("proposed, message", [
    (DRAFT_TYPES.replace("  ImageManifest:", "  imageManifest:", 1), "CamelCase"),
    (DRAFT_TYPES.replace("  ImageManifest:", "  Pod:", 1), "collides"),
    (DRAFT_TYPES.replace("ImageManifest", "Blob"), "collides"),
])
def test_draft_type_declarations_are_refused(tmp_path, proposed, message):
    directory = _drafts(tmp_path)
    with _live(tmp_path, seed=(), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            async with Client(live.front) as client:
                result = await client.call_tool(
                    "draft_mapping", {"server": "solo", "yaml_text": proposed}
                )
                assert result.data["ok"] is False
                assert message.lower() in result.data["error"].lower()
            assert not list((store.path.parent / "drafts").glob("*.yaml"))
        _on_loop(viewer, scenario)


# -- review fixes (26a429b): approval collisions, unmapped declaration keys,
# and joins that differ only in edge type -------------------------------


def _declaration(server):
    return {
        "server": server,
        "read_tools": ["read"],
        "types": {"ImageDigest": {"key": "digest"}},
        "tools": {"read": {"node": "ImageDigest", "key": "digest",
                           "props": {"digest": "digest"}}},
    }


def test_joins_differing_only_in_edge_type_are_distinct_rules(tmp_path):
    raw = _declaration("registry")
    raw["tools"]["tags"] = {"node": "ImageTag", "key": "tag",
                            "props": {"tag": "tag"}}
    raw["joins"] = [
        {"from": "ImageDigest.digest", "to": "ImageTag.tag", "edge": edge}
        for edge in ["HAS_TAG", "REFERENCES"]
    ]
    (tmp_path / "registry.yaml").write_text(yaml.safe_dump(raw))
    with SessionGraph() as graph:
        mapper = Mapper(graph, load_mappings(tmp_path))
        for tool in ("read", "tags"):
            mapper.map_call("registry", tool, {"digest": "same", "tag": "same"},
                            call_id=tool, called_at="2026-11-18T00:00:00Z")
        edges = graph.db.execute(
            "MATCH ()-[r]->() WHERE type(r) <> 'OBSERVED' RETURN type(r) AS type"
        ).fetchall()
        assert {row["type"] for row in edges} == {"HAS_TAG", "REFERENCES"}
        assert mapper.join_stats()["ImageDigest.digest -> ImageTag.tag"] == {
            "matched": 2, "dangling": 0,
        }


def test_second_approval_cannot_collide_with_unapplied_first(tmp_path):
    maps = tmp_path / "maps"
    maps.mkdir()
    for name in ("a", "b"):
        (maps / f"{name}.yaml").write_text(
            yaml.safe_dump({"server": name, "read_tools": ["read"]})
        )
    current = SimpleNamespace(
        mapper=SimpleNamespace(mappings=load_mappings(maps))
    )
    drafts = DraftMappings(lambda: current, tmp_path / "data", maps)
    ids = {
        name: drafts.submit(name, yaml.safe_dump(_declaration(name)))["draft_id"]
        for name in ("a", "b")
    }
    drafts.approve("a", ids["a"])
    with pytest.raises(MappingError, match="collid"):
        drafts.approve("b", ids["b"])
    assert "ImageDigest" in (maps / "a.yaml").read_text()


def test_near_limit_approved_mapping_still_blocks_duplicate_declarations(tmp_path):
    maps = tmp_path / "maps"
    maps.mkdir()
    for name in ("a", "b"):
        (maps / f"{name}.yaml").write_text(
            yaml.safe_dump({"server": name, "read_tools": ["read"]})
        )
    current = SimpleNamespace(
        mapper=SimpleNamespace(mappings=load_mappings(maps))
    )
    drafts = DraftMappings(lambda: current, tmp_path / "data", maps)
    text = yaml.safe_dump(_declaration("a"))
    text += "# padding\n" * ((MAX_DRAFT_BYTES - len(text.encode()) - 5) // 10)
    assert len(text.encode()) <= MAX_DRAFT_BYTES
    ids = {
        name: drafts.submit(name, candidate)["draft_id"]
        for name, candidate in (("a", text), ("b", yaml.safe_dump(_declaration("b"))))
    }
    drafts.approve("a", ids["a"])
    # The approval header may push the file past the body cap, but never past
    # the inspectable file cap: the collision scan must still read it.
    assert (maps / "a.yaml").stat().st_size > MAX_DRAFT_BYTES
    with pytest.raises(MappingError, match="collid"):
        drafts.approve("b", ids["b"])
    from karto.drafts import MAX_FILE_BYTES
    assert (maps / "a.yaml").stat().st_size <= MAX_FILE_BYTES


def test_oversized_mapping_file_is_refused_not_skipped(tmp_path):
    maps = tmp_path / "maps"
    maps.mkdir()
    (maps / "solo.yaml").write_text("server: solo\nread_tools: [read]\n")
    (maps / "a.yaml").write_text(
        yaml.safe_dump(_declaration("a"))
        + "# padding\n" * (MAX_DRAFT_BYTES // 10 + 100)
    )
    current = SimpleNamespace(
        mapper=SimpleNamespace(mappings=load_mappings(maps))
    )
    drafts = DraftMappings(lambda: current, tmp_path / "data", maps)
    with pytest.raises(MappingError, match="too large to inspect"):
        drafts.submit("solo", yaml.safe_dump(_declaration("solo")))


def test_declaration_keys_do_not_certify_unmapped_join_properties(tmp_path):
    maps = tmp_path / "maps"
    maps.mkdir()
    (maps / "solo.yaml").write_text("server: solo\nread_tools: [read]\n")
    current = SimpleNamespace(
        mapper=SimpleNamespace(mappings=load_mappings(maps))
    )
    drafts = DraftMappings(lambda: current, tmp_path / "data", maps)
    raw = _declaration("solo")
    raw["tools"]["read"].pop("props")
    raw["tools"]["read"]["edges"] = [
        {"type": "RUNS_IMAGE", "to": "ImageTag", "key": "tag",
         "props": {"tag": "tag"}},
    ]
    raw["joins"] = [
        {"from": "ImageDigest.digest", "to": "ImageTag.tag", "edge": "HAS_TAG"}
    ]
    with pytest.raises(MappingError, match="undefined"):
        drafts.validate("solo", yaml.safe_dump(raw))


def test_loader_refuses_symlinked_mapping_files(tmp_path):
    (tmp_path / "b.yaml").write_text("server: b\nread_tools: [read]\n")
    target = tmp_path / "c-target.yaml"
    target.write_text(yaml.safe_dump(_declaration("c")))
    (tmp_path / "c.yaml").symlink_to(target)
    with pytest.raises(MappingError, match="c.yaml is a symlink"):
        load_mappings(tmp_path)


def test_symlinked_mapping_cannot_escape_approval_validation(tmp_path):
    maps = tmp_path / "maps"
    maps.mkdir()
    (maps / "b.yaml").write_text("server: b\nread_tools: [read]\n")
    current = SimpleNamespace(
        mapper=SimpleNamespace(mappings=load_mappings(maps))
    )
    drafts = DraftMappings(lambda: current, tmp_path / "data", maps)
    pending = drafts.submit("b", yaml.safe_dump(_declaration("b")))
    target = tmp_path / "c-target.yaml"
    target.write_text(yaml.safe_dump(_declaration("c")))
    (maps / "c.yaml").symlink_to(target)
    with pytest.raises(MappingError, match="symlink"):
        drafts.approve("b", pending["draft_id"])
