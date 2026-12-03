"""Tests for the launcher command-line entry point."""

import importlib
import json
import sys
from types import SimpleNamespace

import run_launcher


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