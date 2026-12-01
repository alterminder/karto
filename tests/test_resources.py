"""Item 1: the replay resources resolve for an installed, no-checkout demo."""

from __future__ import annotations

from pathlib import Path

import pytest

from karto import resources


def test_explicit_config_always_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "custom.yaml"
    cfg.write_text("mappings: mappings\n", encoding="utf-8")
    path, bundled = resources.resolve_replay_config(cfg)
    assert path == cfg
    assert bundled is False


def test_working_directory_config_is_preferred(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "proxy.yaml").write_text("mappings: mappings\n", encoding="utf-8")
    path, bundled = resources.resolve_replay_config(None)
    assert path == (tmp_path / "proxy.yaml").resolve()
    assert bundled is False


def test_bundled_config_used_when_no_checkout(tmp_path, monkeypatch):
    # No cwd proxy.yaml and no source checkout: fall back to the packaged copy.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(resources, "checkout_replay_dir", lambda: None)
    bundled_root = tmp_path / "_resources"
    bundled_root.mkdir()
    (bundled_root / "proxy.yaml").write_text("mappings: mappings\n", encoding="utf-8")
    monkeypatch.setattr(resources, "bundled_replay_dir", lambda: bundled_root)
    path, bundled = resources.resolve_replay_config(None)
    assert path == bundled_root / "proxy.yaml"
    assert bundled is True


def test_missing_everywhere_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(resources, "checkout_replay_dir", lambda: None)
    monkeypatch.setattr(resources, "bundled_replay_dir", lambda: None)
    with pytest.raises(FileNotFoundError):
        resources.resolve_replay_config(None)


def test_user_evidence_root_honors_xdg_data_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert resources.user_evidence_root() == tmp_path / "karto" / "evidence"


def test_fixtures_dir_env_override_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("KARTO_FIXTURES_DIR", str(tmp_path / "fx"))
    assert resources.replay_fixtures_dir() == tmp_path / "fx"


def test_fixtures_dir_prefers_bundled_then_checkout(tmp_path, monkeypatch):
    monkeypatch.delenv("KARTO_FIXTURES_DIR", raising=False)
    bundled_root = tmp_path / "_resources"
    (bundled_root / "fixtures").mkdir(parents=True)
    monkeypatch.setattr(resources, "bundled_replay_dir", lambda: bundled_root)
    assert resources.replay_fixtures_dir() == bundled_root / "fixtures"

    monkeypatch.setattr(resources, "bundled_replay_dir", lambda: None)
    checkout = tmp_path / "repo"
    (checkout / "fixtures").mkdir(parents=True)
    monkeypatch.setattr(resources, "checkout_replay_dir", lambda: checkout)
    assert resources.replay_fixtures_dir() == checkout / "fixtures"


def test_bundled_dir_detection_reads_package_resources(tmp_path, monkeypatch):
    # bundled_replay_dir() returns a real filesystem path only when the packaged
    # _resources/proxy.yaml exists; otherwise None (the source-checkout case).
    pkg = tmp_path / "pkg"
    (pkg / "_resources").mkdir(parents=True)
    monkeypatch.setattr(resources, "files", lambda name: pkg)
    assert resources.bundled_replay_dir() is None
    (pkg / "_resources" / "proxy.yaml").write_text("mappings: mappings\n")
    assert resources.bundled_replay_dir() == pkg / "_resources"