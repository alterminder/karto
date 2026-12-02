"""Handoff Step 1: verify-evidence, the demo's handoff block, and the read-only
Relate MCP route a fixing agent opens the path file through."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import shutil
from pathlib import Path

import pytest

from karto.cli import main
from karto.demo import run_demo
from karto.handoff import GATE, mcp_config

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"
ANSWERS = SAMPLES / "answers.jsonl"
SAMPLE = SAMPLES / "incident_path.rl"
PATH_QUERY = (
    "MATCH p = shortestPath((a:Alert)-[*]-(b:PullRequest)) "
    "RETURN [n IN nodes(p) | labels(n)[0] + ' ' + n.key] AS path"
)


def _verify(capsys, *args: str) -> tuple[int, str]:
    code = main(["verify-evidence", *map(str, args)])
    return code, capsys.readouterr().out


@pytest.fixture(scope="module")
def demo_run(tmp_path_factory):
    root = tmp_path_factory.mktemp("evidence")
    # Python-level capture only: the stdio stubs inherit the OS stdout.
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = run_demo(ROOT / "proxy.yaml", evidence_root=root)
    (directory,) = root.iterdir()
    return code, buffer.getvalue(), directory


def test_demo_prints_the_handoff_block_and_exits_zero(demo_run):
    code, out, directory = demo_run
    assert code == 0
    assert "DEMO OK" in out
    handoff = out[out.index("Handoff") :]
    path_file = (directory / "path_0005.rl").resolve()
    digest = hashlib.sha256(path_file.read_bytes()).hexdigest()
    assert f"path file: {path_file}" in handoff
    assert f"sha256:    {digest}" in handoff
    assert "karto verify-evidence" in handoff
    assert "--mcp stdio --read-only" in handoff
    # The handoff block comes after the ledger report, before the snapshot line.
    assert out.index("Ledger directory") < out.index("Handoff") < out.index("Session snapshot")


def test_verify_ok_on_a_fresh_demo_ledger(demo_run, capsys):
    _, _, directory = demo_run
    code, out = _verify(capsys, directory / "answers.jsonl")
    assert code == 0
    # Three found paths and two partial ones, all digest-verified.
    assert out.count("OK ") == 5 and "MISMATCH" not in out


def test_verify_ok_on_the_committed_sample(capsys):
    code, out = _verify(capsys, ANSWERS, SAMPLE)
    assert code == 0
    assert out.startswith("OK ")


def test_verify_mismatch_when_one_byte_changes(tmp_path, capsys):
    copy = tmp_path / "incident_path.rl"
    data = bytearray(SAMPLE.read_bytes())
    data[len(data) // 2] ^= 0x01
    copy.write_bytes(bytes(data))
    code, out = _verify(capsys, ANSWERS, copy)
    assert code == 1
    assert out.startswith("MISMATCH")


def test_verify_reports_a_missing_file(tmp_path, capsys):
    code, out = _verify(capsys, ANSWERS, tmp_path / "incident_path.rl")
    assert code == 1
    assert out.startswith("MISSING") and "file not found" in out
    # A ledger whose path file was deleted fails the same way.
    shutil.copy(ANSWERS, tmp_path / "answers.jsonl")
    code, out = _verify(capsys, tmp_path / "answers.jsonl")
    assert code == 1 and "MISSING" in out
    code, out = _verify(capsys, tmp_path / "nope.jsonl")
    assert code == 1 and "answers file not found" in out


def test_verify_refuses_a_path_file_outside_the_run_directory(tmp_path, capsys):
    """A record may name only a file beside answers.jsonl: a hashed
    ../../etc/hosts must never print OK."""
    outside = tmp_path / "outside.rl"
    outside.write_bytes(b"not evidence")
    run = tmp_path / "run"
    run.mkdir()
    record = {"record": "answer_path", "path_subgraph_file": "../outside.rl",
              "path_subgraph_sha256": hashlib.sha256(b"not evidence").hexdigest()}
    (run / "answers.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    code, out = _verify(capsys, run / "answers.jsonl")
    assert code == 1 and "OK" not in out


def test_verify_skips_lines_that_are_not_records(tmp_path, capsys):
    shutil.copy(SAMPLE, tmp_path / SAMPLE.name)
    lines = ANSWERS.read_text(encoding="utf-8")
    (tmp_path / "answers.jsonl").write_text("[1]\n" + lines, encoding="utf-8")
    code, out = _verify(capsys, tmp_path / "answers.jsonl", tmp_path / SAMPLE.name)
    assert code == 0 and out.startswith("OK"), out


def test_handwritten_configs_match_the_generated_gate():
    import re

    for doc in (ROOT / "docs/site/handoff.md", SAMPLES / "README.md"):
        blocks = re.findall(r"```json\n(.*?)```", doc.read_text(), re.S)
        configs = [json.loads(b) for b in blocks if "incident-evidence" in b]
        assert configs, doc
        for config in configs:
            args = config["mcpServers"]["incident-evidence"]["args"]
            assert args[:3] == ["-c", GATE, "sh"] and len(args) == 5, doc


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_mode)
        for p in sorted(root.rglob("*"))
    }


def test_docker_export_helper_refuses_anything_but_a_run_id(tmp_path):
    """The handoff doc's helper body, run without Docker: /evidence and /out are
    remapped into a temp layout. Only a 32-hex run ID copies; nothing outside
    /out/<run> is created or changed."""
    import os
    import re
    import subprocess

    readme = (ROOT / "docs/site/handoff.md").read_text()
    body = re.search(r"alpine \\\n\s+sh -c '([^']*)' sh \"\$RUN\"", readme).group(1)
    evidence, out = tmp_path / "evidence", tmp_path / "out"
    body = body.replace("/evidence/", f"{evidence}/").replace("/out", str(out))

    run_id = "0123456789abcdef0123456789abcdef"
    (evidence / run_id).mkdir(parents=True)
    (evidence / run_id / "answers.jsonl").write_text("{}\n")
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "canary").write_text("outside")
    (out / "earlier").mkdir(parents=True)
    (out / "earlier" / "keep").write_text("an unrelated earlier handoff")
    owner = f"{os.getuid()}:{os.getgid()}"

    def run(value: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", "-c", body, "sh", value, owner], capture_output=True, text=True
        )

    before = _tree(tmp_path)
    for bad in ("../x", "", "/etc", run_id.upper(), run_id + "0", run_id[:-1] + "/"):
        result = run(bad)
        assert result.returncode != 0, bad
        assert "RUN must be a 32-character lowercase hex run ID" in result.stderr
        assert _tree(tmp_path) == before, bad

    result = run(run_id)
    assert result.returncode == 0, result.stderr
    assert (out / run_id / "answers.jsonl").read_text() == "{}\n"
    after = _tree(tmp_path)
    changed = {k for k in after if after[k] != before.get(k)} | (before.keys() - after.keys())
    assert changed == {"out", f"out/{run_id}", f"out/{run_id}/answers.jsonl"}
    # Re-exporting is idempotent: no nested out/<run>/<run>.
    assert run(run_id).returncode == 0
    assert not (out / run_id / run_id).exists()


# -- the fixer's side: Relate's own MCP server, read-only -------------------
# relate-db (the Python wheel) ships no CLI; `relate` is Relate's separate
# release binary (https://relatedb.ai/install.sh). Skipped when not installed.

needs_relate = pytest.mark.skipif(
    shutil.which("relate") is None or shutil.which("karto") is None,
    reason="the relate CLI (and karto) must be on PATH",
)


def _session(config: dict, calls):
    from fastmcp import Client

    async def run():
        async with Client(config) as client:
            return await calls(client)

    return asyncio.run(run())


@needs_relate
def test_relate_mcp_serves_the_sample_read_only(tmp_path):
    copy = tmp_path / "incident_path.rl"
    shutil.copy(SAMPLE, copy)
    before = hashlib.sha256(copy.read_bytes()).hexdigest()

    async def calls(client):
        tools = sorted(tool.name for tool in await client.list_tools())
        path = await client.call_tool("read_cypher", {"statement": PATH_QUERY})
        write = await client.call_tool(
            "read_cypher", {"statement": "CREATE (:X {key: 'x'})"}, raise_on_error=False
        )
        multi = await client.call_tool(
            "read_cypher",
            {"statement": "MATCH (n) RETURN count(n); CREATE (:X {key: 'x'})"},
            raise_on_error=False,
        )
        return tools, path, write, multi

    tools, path, write, multi = _session(mcp_config(ANSWERS, copy), calls)
    assert tools == ["get_schema", "read_cypher"]  # no write_cypher
    assert "Alert CheckoutHigh5xx/shop/checkout-7f9c" in path.content[0].text
    assert "PullRequest 42" in path.content[0].text
    assert write.is_error and multi.is_error
    assert hashlib.sha256(copy.read_bytes()).hexdigest() == before


@needs_relate
def test_relate_mcp_config_refuses_to_start_on_a_digest_mismatch(tmp_path):
    copy = tmp_path / "incident_path.rl"
    data = bytearray(SAMPLE.read_bytes())
    data[-1] ^= 0x01
    copy.write_bytes(bytes(data))

    async def calls(client):
        return await client.list_tools()

    with pytest.raises(Exception):
        _session(mcp_config(ANSWERS, copy), calls)


@needs_relate
def test_replacing_the_original_after_verification_does_not_change_what_relate_serves(
    tmp_path,
):
    """The verify/open race: a writer swaps the original file right after the
    digest check passes. The gate serves its private, verified copy, so the
    swapped-in bundle (with an extra Injected node) is never opened."""
    import os

    import relate

    original = tmp_path / "evidence" / "incident_path.rl"
    original.parent.mkdir()
    shutil.copy(SAMPLE, original)
    swap = tmp_path / "swap.rl"
    shutil.copy(SAMPLE, swap)
    db = relate.connect(str(swap))
    try:
        db.execute("CREATE (:Injected {key: 'x'})").consume()
    finally:
        db.close()

    # A `karto` shim that runs the real verifier, then replaces the original:
    # the worst moment, between the check and relate's open.
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    shim = shim_dir / "karto"
    shim.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$3" > "$COPY_LOG"\n"$REAL_KARTO" "$@"; rc=$?\n'
        'cp "$SWAP_SRC" "$SWAP_DST.tmp" && mv "$SWAP_DST.tmp" "$SWAP_DST"\n'
        "exit $rc\n"
    )
    shim.chmod(0o755)
    copy_log = tmp_path / "copy.log"

    config = mcp_config(ANSWERS, original)
    config["mcpServers"]["incident-evidence"]["env"] = {
        **os.environ,
        "PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}",
        "REAL_KARTO": shutil.which("karto"),
        "SWAP_SRC": str(swap),
        "SWAP_DST": str(original),
        "COPY_LOG": str(copy_log),
    }

    async def calls(client):
        injected = await client.call_tool(
            "read_cypher", {"statement": "MATCH (n:Injected) RETURN count(n) AS c"}
        )
        path = await client.call_tool("read_cypher", {"statement": PATH_QUERY})
        # The gate's actual private directory, while relate is serving.
        copy = Path(copy_log.read_text().strip())
        return injected, path, copy, copy.parent.is_dir(), copy.is_file()

    injected, path, copy, dir_during, file_during = _session(config, calls)
    # The swap really happened, yet relate served the verified copy.
    assert hashlib.sha256(original.read_bytes()).hexdigest() == hashlib.sha256(
        swap.read_bytes()
    ).hexdigest()
    assert json.loads(injected.content[0].text)["rows"] == [{"c": 0}]
    assert "PullRequest 42" in path.content[0].text
    # The verified copy kept its basename and lived in the gate's own mktemp
    # directory, which the EXIT trap removes once relate exits.
    assert copy.name == original.name and copy.parent != original.parent
    assert dir_during and file_during
    assert not copy.parent.exists()


# -- karto handoff-config: the host-side step after a Docker export ------------

# Directory names that would break any hand-built shell or JSON quoting.
NASTY_DIRS = ["with space", "q\"uo'te", "semi;colon", "$(touch pwned)", "back`tick`"]


def _export_copy(demo_dir: Path, parent: Path) -> Path:
    """The demo run directory copied under ``parent``, as an export leaves it."""
    target = parent / demo_dir.name
    shutil.copytree(demo_dir, target)
    return target


def _handoff_config(capsys, *args) -> tuple[int, str, str]:
    code = main(["handoff-config", *map(str, args)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.mark.parametrize("name", NASTY_DIRS)
def test_handoff_config_prints_the_panel_config_with_the_given_host_paths(
    demo_run, tmp_path, capsys, name
):
    from karto.handoff import _path_records, handoff_block

    _, _, directory = demo_run
    run = _export_copy(directory, (tmp_path / name).resolve())
    answers, path_file = run / "answers.jsonl", run / "path_0004.rl"
    code, out, err = _handoff_config(capsys, answers, path_file)
    assert code == 0, err
    assert "OK " in err  # the check's report stays off stdout
    config = json.loads(out)
    args = config["mcpServers"]["incident-evidence"]["args"]
    assert args == ["-c", GATE, "sh", str(answers), str(path_file)]
    assert config == mcp_config(answers, path_file)
    # Byte for byte what the demo's handoff block (and so the panel) prints.
    (record,) = [r for r in _path_records(answers) if r["path_subgraph_file"] == path_file.name]
    block = handoff_block(answers, record)
    printed = block.split("read_cypher only):\n", 1)[1].rsplit("\n  3. ", 1)[0]
    assert out.rstrip("\n") == "\n".join(line[5:] for line in printed.splitlines())
    assert not list(tmp_path.rglob("pwned"))


def test_handoff_config_refuses_on_a_digest_mismatch_or_a_missing_file(
    demo_run, tmp_path, capsys
):
    _, _, directory = demo_run
    run = _export_copy(directory, tmp_path)
    path_file = run / "path_0004.rl"
    data = bytearray(path_file.read_bytes())
    data[len(data) // 2] ^= 0x01
    path_file.write_bytes(bytes(data))
    code, out, err = _handoff_config(capsys, run / "answers.jsonl", path_file)
    assert code == 1 and out == ""
    assert "MISMATCH" in err and "no config written" in err
    path_file.unlink()
    code, out, err = _handoff_config(capsys, run / "answers.jsonl", path_file)
    assert code == 1 and out == "" and "MISSING" in err


def _readme_export_block() -> str:
    import re

    readme = (ROOT / "docs/site/handoff.md").read_text(encoding="utf-8")
    (block,) = re.findall(r"```sh\n(\s+RUN=<run_uuid>.*?)```", readme, re.S)
    return block


@pytest.mark.parametrize("name", ["plain", *NASTY_DIRS])
def test_readme_export_and_config_steps_run_end_to_end_without_docker(
    demo_run, tmp_path, name
):
    """The handoff doc's two steps as documented, with Docker swapped for a plain
    ``sh -c``: /evidence and /out are remapped to temp directories, and the
    working directory carries the nasty name."""
    import os
    import subprocess
    import sys

    from karto.handoff import DOCKER_EXPORT

    _, _, directory = demo_run
    run_id = directory.name
    block = _readme_export_block()
    assert block.replace("\n   ", "\n").strip() == DOCKER_EXPORT.strip()
    docker = (
        'docker run --rm -v karto-evidence:/evidence:ro -v "$PWD/handoff:/out" alpine \\\n'
        "     sh -c"
    )
    assert docker in block
    script = (
        block.replace(docker, "sh -c")
        .replace("/evidence/", "$EVIDENCE/")
        .replace('"/out/', '"$OUT/')
    )
    evidence = tmp_path / "evidence"
    _export_copy(directory, evidence)
    cwd = (tmp_path / name).resolve()
    cwd.mkdir()
    env = {
        **os.environ,
        "PWD": str(cwd),
        "OUT": str(cwd / "handoff"),
        "EVIDENCE": str(evidence),
        # The venv's own karto, whatever PATH the test runner has.
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
    }

    def run(run_value: str, file_value: str = "path_0004.rl"):
        text = script.replace("<run_uuid>", run_value).replace("<path_file>", file_value)
        return subprocess.run(
            ["sh", "-c", text], cwd=cwd, env=env, capture_output=True, text=True
        )

    result = run(run_id)
    assert result.returncode == 0, result.stderr
    exported = cwd / "handoff" / run_id
    config = json.loads((exported / "mcp.json").read_text())
    answers, path_file = exported / "answers.jsonl", exported / "path_0004.rl"
    assert config == mcp_config(answers, path_file)
    assert main(["verify-evidence", str(answers), str(path_file)]) == 0
    assert not list(tmp_path.rglob("pwned"))

    # A tampered export: no config, a non-zero exit.
    data = bytearray(path_file.read_bytes())
    data[-1] ^= 0x01
    (evidence / run_id / "path_0004.rl").write_bytes(bytes(data))
    result = run(run_id)
    assert result.returncode != 0 and "MISMATCH" in result.stderr
    assert (exported / "mcp.json").read_text() == ""
    # A bad run ID stops before step 2.
    result = run("../x")
    assert result.returncode != 0 and "RUN must be" in result.stderr
    assert not (cwd / "handoff" / "../x" / "mcp.json").exists()
