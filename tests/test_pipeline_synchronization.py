"""Pipeline integration tests for generic synchronization checkpoints."""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType, SimpleNamespace

from openscope_experimental_launcher.launchers.base_launcher import BaseLauncher
from openscope_experimental_launcher.utils import checkpoint_sync, git_manager


def _launcher(tmp_path: Path, monkeypatch, pipeline) -> BaseLauncher:
    params = {
        "launcher": "base",
        "repository_url": "https://example.com/repo.git",
        "repository_commit_hash": "main",
        "local_repository_path": str(tmp_path),
        "script_path": "workflow.bonsai",
        "subject_id": "mouse",
        "user_id": "tester",
        "session_uuid": "session-1",
        "output_root_folder": str(tmp_path / "out"),
        "synchronization_defaults": {"timeout_seconds": 123},
        "pre_acquisition_pipeline": pipeline,
    }
    path = tmp_path / "params.json"
    path.write_text(json.dumps(params), encoding="utf-8")
    monkeypatch.setattr(git_manager, "setup_repository", lambda _params: True)
    launcher = BaseLauncher(param_file=str(path))
    output = tmp_path / "out" / "session-1"
    output.mkdir(parents=True)
    launcher.output_session_folder = str(output)
    launcher.session_uuid = "session-1"
    return launcher


def test_bypass_offered_with_checkpoints_and_strips_them(tmp_path, monkeypatch):
    """Operator bypass is available despite checkpoints; bypassing removes them."""
    pipeline = [
        {
            "module_type": "launcher_module",
            "module_path": "alpha",
            "synchronization": {"checkpoint_id": "cp-a"},
        }
    ]
    launcher = _launcher(tmp_path, monkeypatch, pipeline)
    launcher.params.update(
        {
            "session_sync_role": "master",
            "session_sync_port": 50321,
            "participant_id": "behavior",
            "synchronization_defaults": {
                "coordination": "tcp",
                "expected_participants": ["behavior", "cameras"],
                "timeout_seconds": 5,
            },
        }
    )

    monkeypatch.setattr(
        "openscope_experimental_launcher.launchers.base_launcher."
        "param_utils.get_user_input",
        lambda *a, **k: "b",
    )

    def no_sync(*_a, **_k):
        raise AssertionError("session sync must not run after bypass")

    monkeypatch.setattr(
        "openscope_experimental_launcher.launchers.base_launcher."
        "session_sync_utils.master_sync",
        no_sync,
    )

    launcher._maybe_synchronize_session_name()

    entry = launcher.params["pre_acquisition_pipeline"][0]
    assert "synchronization" not in entry
    assert "synchronization_defaults" not in launcher.params
    assert launcher.params["session_uuid"]


def _install_modules(monkeypatch, results):
    original_import = __import__(
        "openscope_experimental_launcher.launchers.base_launcher",
        fromlist=["importlib"],
    ).importlib.import_module

    def import_module(name):
        prefix = "openscope_experimental_launcher.pre_acquisition."
        if not name.startswith(prefix):
            return original_import(name)
        module_name = name.removeprefix(prefix)
        module = ModuleType(name)

        def run_pre_acquisition(_params):
            results.append(module_name)
            return 1 if module_name == "fail" else 0

        module.run_pre_acquisition = run_pre_acquisition
        return module

    monkeypatch.setattr(
        "openscope_experimental_launcher.launchers.base_launcher.importlib.import_module",
        import_module,
    )


def test_failed_module_synchronizes_before_abort_policy(tmp_path, monkeypatch):
    calls = []
    modules = []
    _install_modules(monkeypatch, modules)
    launcher = _launcher(
        tmp_path,
        monkeypatch,
        [
            {
                "module_type": "launcher_module",
                "module_path": "fail",
                "on_failure": "abort",
                "synchronization": {
                    "coordination": "tcp",
                    "checkpoint_id": "ready",
                    "participant_id": "master",
                    "expected_participants": ["master", "slave"],
                },
            },
            {"module_type": "launcher_module", "module_path": "after"},
        ],
    )

    def synchronize(settings, **kwargs):
        calls.append((settings, kwargs))
        assert kwargs["module_success"] is False
        return SimpleNamespace(effective_success=False)

    monkeypatch.setattr(checkpoint_sync, "synchronize_checkpoint", synchronize)

    assert launcher.run_pre_acquisition() is False
    assert modules == ["fail"]
    assert len(calls) == 1
    assert calls[0][1]["defaults"] == {"timeout_seconds": 123}
    assert calls[0][1]["next_step"] == "after"
    assert launcher._stage_abort["pre_acquisition_pipeline"] is True


def test_partner_continue_result_allows_next_module(tmp_path, monkeypatch):
    modules = []
    _install_modules(monkeypatch, modules)
    launcher = _launcher(
        tmp_path,
        monkeypatch,
        [
            {
                "module_type": "launcher_module",
                "module_path": "first",
                "synchronization": {
                    "coordination": "tcp",
                    "checkpoint_id": "ready",
                    "participant_id": "master",
                    "expected_participants": ["master", "slave"],
                    "on_partner_failure": "continue",
                },
            },
            {"module_type": "launcher_module", "module_path": "after"},
        ],
    )
    monkeypatch.setattr(
        checkpoint_sync,
        "synchronize_checkpoint",
        lambda *_args, **_kwargs: SimpleNamespace(effective_success=True),
    )

    assert launcher.run_pre_acquisition() is True
    assert modules == ["first", "after"]


def test_checkpoint_exception_uses_existing_failure_policy(tmp_path, monkeypatch):
    modules = []
    _install_modules(monkeypatch, modules)
    launcher = _launcher(
        tmp_path,
        monkeypatch,
        [
            {
                "module_type": "launcher_module",
                "module_path": "first",
                "on_failure": "continue",
                "synchronization": {
                    "coordination": "tcp",
                    "checkpoint_id": "ready",
                    "participant_id": "master",
                    "expected_participants": ["master", "slave"],
                },
            },
            {"module_type": "launcher_module", "module_path": "after"},
        ],
    )

    def fail_sync(*_args, **_kwargs):
        raise TimeoutError("slave did not report")

    monkeypatch.setattr(checkpoint_sync, "synchronize_checkpoint", fail_sync)

    assert launcher.run_pre_acquisition() is False
    assert modules == ["first", "after"]
    assert launcher._stage_abort["pre_acquisition_pipeline"] is False
