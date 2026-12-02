import os

import pytest


def pytest_collection_modifyitems(config, items):
    """KARTO_TEST_SHARD=i/n keeps shard i of n: whole files, largest first
    into the lightest shard. File size stands in for run time."""
    shard = os.environ.get("KARTO_TEST_SHARD")
    if not shard:
        return
    index, total = (int(part) for part in shard.split("/"))
    files = sorted({item.path for item in items}, key=lambda path: (-path.stat().st_size, str(path)))
    load, owner = [0] * total, {}
    for path in files:
        owner[path] = load.index(min(load))
        load[owner[path]] += path.stat().st_size
    config.hook.pytest_deselected(items=[item for item in items if owner[item.path] != index])
    items[:] = [item for item in items if owner[item.path] == index]


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    # `karto serve` opens the Connections store; keep every test (and the serve
    # subprocesses, which inherit the environment) out of the user's data dir.
    # A sibling of tmp_path, not inside it: tests use tmp_path as the evidence
    # root and expect only run directories there.
    monkeypatch.setenv("KARTO_DATA_DIR", f"{tmp_path}-karto-data")
