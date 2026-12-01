import pytest


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    # `karto serve` opens the Connections store; keep every test (and the serve
    # subprocesses, which inherit the environment) out of the user's data dir.
    # A sibling of tmp_path, not inside it: tests use tmp_path as the evidence
    # root and expect only run directories there.
    monkeypatch.setenv("KARTO_DATA_DIR", f"{tmp_path}-karto-data")
