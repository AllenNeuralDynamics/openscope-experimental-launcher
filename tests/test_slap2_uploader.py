"""Tests for the final post-acquisition SLAP2 upload gate."""

import json
import logging
from pathlib import Path
import sys
from types import ModuleType

import pytest

from openscope_experimental_launcher.post_acquisition import slap2_uploader


@pytest.fixture(autouse=True)
def _confirm_transfer_service_upload(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _ready_session(tmp_path: Path):
    archive_root = tmp_path / "archive" / "subject_2026-01-02_03-04-05"
    slap2_dir = archive_root / "slap2"
    dynamic_dir = slap2_dir / "dynamic_data"
    dynamic_dir.mkdir(parents=True)

    for filename in ("acquisition_DMD1.meta", "acquisition_DMD1.dat"):
        archived_file = dynamic_dir / filename
        archived_file.write_text("payload", encoding="utf-8")

    instrument = slap2_dir / "instrument.json"
    instrument.write_text('{"instrument": true}', encoding="utf-8")
    return archive_root, slap2_dir


def _install_fake_onprem(monkeypatch, *, upload_result=None, upload_error=None):
    package = ModuleType("slap2_onprem_handling")
    module = ModuleType("slap2_onprem_handling.upload_slap2")
    calls = {}

    def generate_metadata_jsons(session_id, session_path, **kwargs):
        calls["generate"] = (session_id, Path(session_path))
        calls["generate_kwargs"] = kwargs
        (Path(session_path) / "acquisition.json").write_text("{}", encoding="utf-8")
        return "123456", "2026-01-02T03:04:05Z"

    def validate_raw_file_structure(session_path):
        calls["validate"] = Path(session_path)

    def upload_session(session_path, subject_id, session_datetime, **kwargs):
        calls["upload"] = (
            Path(session_path),
            subject_id,
            session_datetime,
            kwargs,
        )
        if upload_error is not None:
            raise upload_error
        return upload_result or {"status_code": 200, "response": {"job_id": "job-1"}}

    module.generate_metadata_jsons = generate_metadata_jsons
    module.validate_raw_file_structure = validate_raw_file_structure
    module.upload_session = upload_session
    package.upload_slap2 = module
    monkeypatch.setitem(sys.modules, "slap2_onprem_handling", package)
    monkeypatch.setitem(sys.modules, "slap2_onprem_handling.upload_slap2", module)
    return calls


def test_installed_onprem_api_supports_project_override():
    import inspect

    from slap2_onprem_handling.upload_slap2 import generate_metadata_jsons

    signature = inspect.signature(generate_metadata_jsons)

    assert "project_name_override" in signature.parameters


def test_disabled_upload_returns_success_without_inspecting_session(tmp_path):
    result = slap2_uploader.run_post_acquisition(
        {"automatic_upload": False, "output_session_folder": str(tmp_path / "missing")}
    )

    assert result == 0
    assert not (tmp_path / "missing").exists()


def test_missing_upload_session_directory_fails_configuration(tmp_path, monkeypatch):
    calls = _install_fake_onprem(monkeypatch)

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(tmp_path / "missing"),
        }
    )

    assert result == 2
    assert calls == {}


def test_uploader_does_not_interpret_launcher_or_archiver_status(tmp_path, monkeypatch):
    archive_root, _ = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)
    _write_json(
        archive_root / "launcher_metadata" / "end_state.json",
        {"process_returncode": 1},
    )
    _write_json(
        archive_root / "launcher_metadata" / "session_archiver_manifest.json",
        {"archive_summary": {"status": "failed"}},
    )

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            "session_uuid": "operator-approved-session",
        }
    )

    assert result == 0
    assert calls["generate"] == ("operator-approved-session", archive_root)
    assert calls["upload"][0] == archive_root


def test_explicit_session_is_prepared_and_default_upload_is_dispatched(tmp_path, monkeypatch):
    archive_root, slap2_dir = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)
    monkeypatch.setattr(
        "builtins.input",
        lambda _prompt: pytest.fail("upload confirmation should be opt-in"),
    )

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            "session_uuid": "session-id",
        }
    )

    assert result == 0
    assert calls["generate"] == ("session-id", archive_root)
    assert calls["generate_kwargs"] == {}
    assert calls["validate"] == archive_root
    assert calls["upload"] == (
        archive_root,
        "123456",
        "2026-01-02T03:04:05Z",
        {"force": False},
    )
    assert (archive_root / "instrument.json").read_text(encoding="utf-8") == (
        slap2_dir / "instrument.json"
    ).read_text(encoding="utf-8")
    log_text = (archive_root / "launcher_metadata" / "upload.log").read_text(
        encoding="utf-8"
    )
    assert "Transfer-service dispatch accepted" in log_text
    assert "job-1" in log_text
    assert "http://aind-data-transfer-service/jobs" in log_text


def test_explicit_project_is_used_without_modifying_project_json(
    tmp_path, monkeypatch
):
    archive_root, _ = _ready_session(tmp_path)
    project_path = archive_root / "behavior" / "project.json"
    original_project = {
        "project_name": "Recorded Project",
        "protocol_id": "2415",
        "operator": "operator.name",
    }
    _write_json(project_path, original_project)
    calls = _install_fake_onprem(monkeypatch)

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            "upload_script_args": {"project": "Explicit Project"},
        }
    )

    assert result == 0
    assert calls["generate_kwargs"] == {
        "project_name_override": "Explicit Project"
    }
    assert calls["upload"][3]["project"] == "Explicit Project"
    assert json.loads(project_path.read_text(encoding="utf-8")) == original_project


@pytest.mark.parametrize(
    ("upload_script_args", "upload_result", "expected_message", "unexpected_text"),
    [
        (
            {"test_upload": True},
            {"dry_run": False, "status_code": 200, "response": {"job_id": "dev-1"}},
            "Check upload status at http://aind-data-transfer-service-dev/jobs",
            "dry run succeeded",
        ),
        (
            {"dry_run": True},
            {"dry_run": True, "payload": {"upload_jobs": []}},
            "SLAP2 upload dry run succeeded; no transfer job was submitted.",
            "/jobs",
        ),
        (
            {"validate_request": True},
            {"dry_run": False, "validated_only": True, "status_code": 200},
            "SLAP2 transfer request validation succeeded; no upload job was submitted.",
            "/jobs",
        ),
    ],
)
def test_upload_outcome_message_matches_submission_mode(
    tmp_path,
    monkeypatch,
    caplog,
    upload_script_args,
    upload_result,
    expected_message,
    unexpected_text,
):
    archive_root, _ = _ready_session(tmp_path)
    _install_fake_onprem(monkeypatch, upload_result=upload_result)
    caplog.set_level(logging.INFO, logger=slap2_uploader.__name__)

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            "upload_script_args": upload_script_args,
        }
    )

    assert result == 0
    assert expected_message in caplog.text
    assert unexpected_text not in caplog.text
    log_text = (archive_root / "launcher_metadata" / "upload.log").read_text(
        encoding="utf-8"
    )
    assert expected_message in log_text
    if upload_script_args.get("dry_run") or upload_script_args.get("validate_request"):
        assert "Transfer-service dispatch accepted" not in log_text


def test_declined_upload_keeps_generated_metadata_without_dispatching(
    tmp_path, monkeypatch
):
    archive_root, _ = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)

    def decline_after_metadata_generation(_prompt):
        assert (archive_root / "acquisition.json").is_file()
        assert calls["validate"] == archive_root
        assert "upload" not in calls
        return "n"

    monkeypatch.setattr("builtins.input", decline_after_metadata_generation)

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            "confirm_before_upload": True,
        }
    )

    assert result == 0
    assert "upload" not in calls
    log_text = (archive_root / "launcher_metadata" / "upload.log").read_text(
        encoding="utf-8"
    )
    assert "Metadata generation and local validation completed" in log_text
    assert "Transfer-service dispatch declined by operator" in log_text


def test_unavailable_confirmation_does_not_dispatch(tmp_path, monkeypatch, caplog):
    archive_root, _ = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)
    monkeypatch.setattr(
        "builtins.input", lambda _prompt: (_ for _ in ()).throw(EOFError())
    )

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            "confirm_before_upload": True,
        }
    )

    assert result == 0
    assert "upload" not in calls
    assert (archive_root / "acquisition.json").is_file()
    assert "Upload confirmation is unavailable" in caplog.text


def test_inline_upload_transfer_settings_are_forwarded_without_schema_duplication(
    tmp_path, monkeypatch
):
    archive_root, _ = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)
    upload_transfer_settings = {
        "run_params": {
            "named_parameters": {"futureParameter": 42},
        },
        "capture_settings": {"tags": ["custom"]},
    }

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            "upload_transfer_settings": upload_transfer_settings,
            "user_email": "operator@aind.org",
        }
    )

    assert result == 0
    assert calls["upload"][3] == {
        "force": False,
        "upload_transfer_settings": upload_transfer_settings,
        "user_email": "operator@aind.org",
    }
    log_text = (archive_root / "launcher_metadata" / "upload.log").read_text(
        encoding="utf-8"
    )
    assert "futureParameter" in log_text
    assert "operator@aind.org" not in log_text


def test_upload_script_args_are_forwarded_and_sensitive_values_are_redacted(
    tmp_path, monkeypatch
):
    archive_root, _ = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            "upload_script_args": {
                "test_upload": True,
                "validate_request": True,
                "user_email": "operator@aind.org",
                "timeout_s": 60,
                "future_onprem_option": "supported-by-newer-version",
            },
        }
    )

    assert result == 0
    assert calls["upload"][3] == {
        "force": False,
        "test_upload": True,
        "validate_request": True,
        "user_email": "operator@aind.org",
        "timeout_s": 60,
        "future_onprem_option": "supported-by-newer-version",
    }
    log_text = (archive_root / "launcher_metadata" / "upload.log").read_text(
        encoding="utf-8"
    )
    assert '"test_upload": true' in log_text
    assert '"user_email": "<configured>"' in log_text
    assert "operator@aind.org" not in log_text


@pytest.mark.parametrize(
    ("params", "expected_error"),
    [
        ({"upload_script_args": ["invalid"]}, "must be a JSON object"),
        (
            {"upload_script_args": {"project": 123}},
            "project must be a string",
        ),
        (
            {"upload_script_args": {"session_path": "forbidden"}},
            "cannot override launcher-owned argument(s): session_path",
        ),
        (
            {"upload_script_args": {"upload_transfer_settings": {}}},
            "cannot override launcher-owned argument(s): upload_transfer_settings",
        ),
        (
            {
                "user_email": "legacy@aind.org",
                "upload_script_args": {"user_email": "nested@aind.org"},
            },
            "not both",
        ),
    ],
)
def test_invalid_upload_script_args_fail_before_metadata_generation(
    tmp_path, monkeypatch, caplog, params, expected_error
):
    archive_root, _ = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            **params,
        }
    )

    assert result == 2
    assert calls == {}
    assert expected_error in caplog.text


def test_settings_path_is_resolved_relative_to_parameter_pack(tmp_path, monkeypatch):
    archive_root, _ = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)
    pack_dir = tmp_path / "packs"
    settings_path = pack_dir / "upload_settings" / "peakth.json"
    _write_json(
        settings_path,
        {"run_params": {"named_parameters": {"peakth": 7}}},
    )

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            "_parameter_file_directory": str(pack_dir),
            "upload_transfer_settings": "upload_settings/peakth.json",
        }
    )

    assert result == 0
    assert calls["upload"][3]["upload_transfer_settings"] == {
        "run_params": {"named_parameters": {"peakth": 7}}
    }


@pytest.mark.parametrize("settings", ["relative/settings.json", ["invalid"]])
def test_invalid_upload_transfer_settings_fail_preflight(
    tmp_path, monkeypatch, settings
):
    archive_root, _ = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)

    result = slap2_uploader.run_post_acquisition(
        {
            "automatic_upload": True,
            "upload_session_dir": str(archive_root),
            "upload_transfer_settings": settings,
        }
    )

    assert result == 2
    assert calls.get("upload", []) == []


def test_missing_submitter_email_fails_and_is_logged(tmp_path, monkeypatch):
    archive_root, _ = _ready_session(tmp_path)
    _install_fake_onprem(
        monkeypatch,
        upload_error=ValueError("A transfer-service user email is required"),
    )

    result = slap2_uploader.run_post_acquisition(
        {"automatic_upload": True, "upload_session_dir": str(archive_root)}
    )

    assert result == 3
    log_text = (archive_root / "launcher_metadata" / "upload.log").read_text(
        encoding="utf-8"
    )
    assert "user email is required" in log_text


def test_metadata_or_transfer_failure_is_logged(tmp_path, monkeypatch):
    archive_root, _ = _ready_session(tmp_path)

    class TransferFailure(RuntimeError):
        pass

    failure = TransferFailure("submission rejected")
    failure.response = type(
        "Response", (), {"status_code": 400, "text": "invalid payload"}
    )()
    _install_fake_onprem(monkeypatch, upload_error=failure)

    result = slap2_uploader.run_post_acquisition(
        {"automatic_upload": True, "upload_session_dir": str(archive_root)}
    )

    assert result == 3
    log_text = (archive_root / "launcher_metadata" / "upload.log").read_text(
        encoding="utf-8"
    )
    assert "submission rejected" in log_text
    assert "HTTP status: 400" in log_text
    assert "invalid payload" in log_text


def test_accepted_upload_succeeds_when_acceptance_log_write_fails(
    tmp_path, monkeypatch, caplog
):
    archive_root, _ = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)
    original_write_event = slap2_uploader._write_event

    def fail_acceptance_log(handle, message):
        if message.startswith("Transfer-service dispatch accepted"):
            raise OSError("log disk unavailable")
        original_write_event(handle, message)

    monkeypatch.setattr(slap2_uploader, "_write_event", fail_acceptance_log)

    result = slap2_uploader.run_post_acquisition(
        {"automatic_upload": True, "upload_session_dir": str(archive_root)}
    )

    assert result == 0
    assert "upload" in calls
    fallback = json.loads(
        (archive_root / "upload_acceptance.json").read_text(encoding="utf-8")
    )
    assert fallback["status"] == "accepted"
    assert fallback["result"]["response"]["job_id"] == "job-1"
    assert "upload.log could not be updated" in caplog.text


def test_upload_log_directory_failure_returns_upload_error(
    tmp_path, monkeypatch, caplog
):
    archive_root, _ = _ready_session(tmp_path)
    calls = _install_fake_onprem(monkeypatch)
    upload_log_parent = archive_root / "launcher_metadata"
    original_mkdir = Path.mkdir

    def fail_upload_log_mkdir(path, *args, **kwargs):
        if path == upload_log_parent:
            raise OSError("network share unavailable")
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_upload_log_mkdir)

    result = slap2_uploader.run_post_acquisition(
        {"automatic_upload": True, "upload_session_dir": str(archive_root)}
    )

    assert result == 3
    assert calls.get("upload", []) == []
    assert "upload.log could not be updated" in caplog.text
