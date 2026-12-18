"""Tests for the launcher command-line entry point."""

import importlib
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import run_launcher


def test_sets_console_title_from_environment(monkeypatch):
    set_title = Mock(return_value=True)
    kernel32 = Mock(SetConsoleTitleW=set_title)
    monkeypatch.setenv(
        run_launcher.CONSOLE_TITLE_ENV,
        "OpenScope Experiment Launcher: behavior-videos",
    )
    monkeypatch.setattr(run_launcher.os, "name", "nt")
    monkeypatch.setattr("ctypes.windll", Mock(kernel32=kernel32))

    run_launcher._set_console_title_from_environment()

    set_title.assert_called_once_with(
        "OpenScope Experiment Launcher: behavior-videos"
    )


def test_main_returns_nonzero_when_launcher_fails(tmp_path, monkeypatch):
    param_file = tmp_path / "params.json"
    param_file.write_text(json.dumps({"launcher": "base"}), encoding="utf-8")
    launcher_module = SimpleNamespace(
        run_from_params=lambda *_args, **_kwargs: False
    )
    monkeypatch.setattr(
        importlib, "import_module", lambda _module_path: launcher_module
    )
    monkeypatch.setattr(
        sys, "argv", ["run_launcher.py", "--param_file", str(param_file)]
    )

    assert run_launcher.main() == 1


def test_main_accepts_positional_param_file(tmp_path, monkeypatch):
    param_file = tmp_path / "params.json"
    param_file.write_text(json.dumps({"launcher": "base"}), encoding="utf-8")
    received = {}
    launcher_module = SimpleNamespace(
        run_from_params=lambda path, **_kwargs: received.setdefault(
            "path", path
        )
        is not None
    )
    monkeypatch.setattr(
        importlib, "import_module", lambda _module_path: launcher_module
    )
    monkeypatch.setattr(sys, "argv", ["run_launcher.py", str(param_file)])

    assert run_launcher.main() == 0
    assert received["path"] == str(param_file)


def test_main_rejects_both_param_file_forms(tmp_path, monkeypatch):
    param_file = tmp_path / "params.json"
    param_file.write_text(json.dumps({"launcher": "base"}), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_launcher.py", str(param_file), "--param_file", str(param_file)],
    )

    with pytest.raises(SystemExit, match="2"):
        run_launcher.main()


def test_main_opens_params_gui(tmp_path, monkeypatch):
    received = {}

    def fake_run_params_gui(folder=None, subject_id=None, user_id=None):
        received["folder"] = folder
        received["subject_id"] = subject_id
        received["user_id"] = user_id
        return 0

    monkeypatch.setattr(
        run_launcher,
        "_run_params_gui",
        fake_run_params_gui,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_launcher.py",
            "--params_gui",
            "true",
            "--param_pack_folder",
            str(tmp_path),
        ],
    )

    assert run_launcher.main() == 0
    assert received["folder"] == str(tmp_path)
    assert received["subject_id"] is None
    assert received["user_id"] is None


def test_main_forwards_identity_overrides(tmp_path, monkeypatch):
    param_file = tmp_path / "params.json"
    param_file.write_text(json.dumps({"launcher": "base"}), encoding="utf-8")
    received = {}

    def fake_run_from_params(path, **kwargs):
        received["path"] = path
        received.update(kwargs)
        return True

    launcher_module = SimpleNamespace(run_from_params=fake_run_from_params)
    monkeypatch.setattr(
        importlib, "import_module", lambda _module_path: launcher_module
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_launcher.py",
            str(param_file),
            "--mouse_id",
            "123456",
            "--operator_id",
            "operator.name",
        ],
    )

    assert run_launcher.main() == 0
    assert received["path"] == str(param_file)
    assert received["overrides"] == {
        "subject_id": "123456",
        "user_id": "operator.name",
    }


def test_main_rejects_param_file_in_gui_mode(tmp_path, monkeypatch):
    param_file = tmp_path / "params.json"
    param_file.write_text(json.dumps({"launcher": "base"}), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_launcher.py", str(param_file), "--params_gui"],
    )

    with pytest.raises(SystemExit, match="2"):
        run_launcher.main()
