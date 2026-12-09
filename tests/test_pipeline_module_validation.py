"""Startup validation tests for configured pipeline modules."""

from __future__ import annotations

import json

import pytest

from openscope_experimental_launcher.launchers.base_launcher import BaseLauncher
from openscope_experimental_launcher.utils import git_manager, schema_validator


def _launcher(tmp_path, monkeypatch, *, pre=None, post=None, repository=False):
    params = {
        "launcher": "base",
        "subject_id": "mouse",
        "user_id": "tester",
        "output_root_folder": str(tmp_path / "output"),
        "pre_acquisition_pipeline": pre or [],
        "post_acquisition_pipeline": post or [],
    }
    if repository:
        params.update(
            {
                "repository_url": "https://example.com/workflow.git",
                "local_repository_path": str(tmp_path / "repositories"),
            }
        )
    param_file = tmp_path / "params.json"
    param_file.write_text(json.dumps(params), encoding="utf-8")
    monkeypatch.setattr(schema_validator, "validate_param_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "openscope_experimental_launcher.utils.rig_config.get_rig_config",
        lambda *_args, **_kwargs: {"rig_id": "test-rig"},
    )
    return BaseLauncher(param_file=str(param_file))


def test_validates_launcher_modules_in_both_pipeline_stages(tmp_path, monkeypatch):
    launcher = _launcher(
        tmp_path,
        monkeypatch,
        pre=["mouse_weight_pre_prompt"],
        post=[
            {
                "module_type": "launcher_module",
                "module_path": "slap2_uploader",
            }
        ],
    )

    launcher._validate_pipeline_modules()


def test_requires_session_archiver_archive_id_before_acquisition(tmp_path, monkeypatch):
    launcher = _launcher(
        tmp_path,
        monkeypatch,
        post=[
            {
                "module_type": "launcher_module",
                "module_path": "session_archiver",
                "module_parameters": {
                    "session_dir": "{output_session_folder}",
                    "network_dir": "network",
                    "backup_dir": "backup",
                },
            }
        ],
    )

    with pytest.raises(RuntimeError, match="requires a nonempty archive_id"):
        launcher._validate_pipeline_modules()


def test_session_archiver_archive_id_falls_back_to_participant_id(
    tmp_path, monkeypatch
):
    """Validation must accept the participant_id fallback the archiver uses."""
    launcher = _launcher(
        tmp_path,
        monkeypatch,
        post=[
            {
                "module_type": "launcher_module",
                "module_path": "session_archiver",
                "module_parameters": {
                    "session_dir": "{output_session_folder}",
                    "network_dir": "network",
                    "backup_dir": "backup",
                },
            }
        ],
    )
    launcher.params["participant_id"] = "behavior-videos"

    launcher._validate_pipeline_modules()


def test_validates_repository_script_module_path(tmp_path, monkeypatch):
    launcher = _launcher(
        tmp_path,
        monkeypatch,
        pre=[
            {
                "module_type": "script_module",
                "module_path": "steps/prepare.py",
            }
        ],
        post=[
            {
                "type": "repo_module",
                "repo_relative_path": "steps/finalize.py",
            }
        ],
        repository=True,
    )
    repository = tmp_path / "repositories" / "workflow" / "steps"
    repository.mkdir(parents=True)
    (repository / "prepare.py").write_text("def run():\n    return 0\n", encoding="utf-8")
    (repository / "finalize.py").write_text("def run():\n    return 0\n", encoding="utf-8")

    launcher._validate_pipeline_modules()


def test_collects_all_invalid_pipeline_module_errors(tmp_path, monkeypatch):
    launcher = _launcher(
        tmp_path,
        monkeypatch,
        pre=[
            "module_that_does_not_exist",
            {"module_type": "unsupported", "module_path": "anything"},
        ],
        post=[
            {"module_type": "launcher_module"},
            {"module_type": "script_module", "module_path": "missing.py"},
        ],
    )

    with pytest.raises(RuntimeError) as exc_info:
        launcher._validate_pipeline_modules()

    message = str(exc_info.value)
    assert "Pipeline module validation failed before acquisition" in message
    assert "pre_acquisition_pipeline[0]" in message
    assert "module_that_does_not_exist" in message
    assert "pre_acquisition_pipeline[1]" in message
    assert "unknown module_type 'unsupported'" in message
    assert "post_acquisition_pipeline[0]: module_path is required" in message
    assert "post_acquisition_pipeline[1]" in message
    assert "requires a configured repository" in message


def test_run_rejects_missing_post_module_before_starting_acquisition(
    tmp_path, monkeypatch
):
    launcher = _launcher(
        tmp_path,
        monkeypatch,
        post=["missing_after_a_long_experiment"],
    )
    started = []
    monkeypatch.setattr(git_manager, "setup_repository", lambda _params: True)
    monkeypatch.setattr(
        launcher,
        "start_experiment",
        lambda: started.append(True) or True,
    )
    monkeypatch.setattr(launcher, "stop", lambda: None)

    assert launcher.run() is False
    assert started == []
