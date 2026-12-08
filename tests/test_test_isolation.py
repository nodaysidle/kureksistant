"""Tests see an empty world: no owner keys, rules, HOME or live daemon port."""
from __future__ import annotations

import os
from pathlib import Path


def test_home_and_config_dirs_are_temporary(tmp_path_factory):
    base = tmp_path_factory.getbasetemp().resolve()
    assert Path(os.environ["HOME"]).resolve().is_relative_to(base)
    assert Path(os.environ["XDG_CONFIG_HOME"]).resolve().is_relative_to(base)


def test_rules_file_points_into_a_temp_dir(tmp_path_factory):
    from core import rules
    assert rules.RULES_PATH.resolve().is_relative_to(tmp_path_factory.getbasetemp().resolve())
    assert rules.load_rules().rules == ()


def test_repo_key_files_are_not_read(tmp_path_factory):
    from memory import config_manager
    from actions import screen_vision
    base = tmp_path_factory.getbasetemp().resolve()
    assert config_manager._load_env_file() == {}
    assert config_manager.CONFIG_FILE.resolve().is_relative_to(base)
    assert config_manager.CONFIG_DIR.resolve().is_relative_to(base)
    assert screen_vision._get_gemini_api_key() == ""
    assert config_manager.get_xai_key() in (None, "")
    assert config_manager.get_openrouter_api_key() in (None, "")
    assert config_manager.get_gemini_key() in (None, "")


def test_openblas_is_single_threaded():
    assert os.environ.get("OPENBLAS_NUM_THREADS") == "1"
