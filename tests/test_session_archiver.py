import json
import os
import hashlib
from pathlib import Path

import pytest

from openscope_experimental_launcher.post_acquisition import session_archiver


def _default_prompt(prompt, default):
    return default


def _destination_manifests(network_dir):
    return sorted(
        (network_dir / "launcher_metadata").glob(
            "session_archiver_manifest_*.json"
        )
    )


def test_session_archiver_defaults_to_two_retries(tmp_path, monkeypatch):
    session_dir = tmp_path / "session"
    source = session_dir / "file.txt"
    session_dir.mkdir()
    source.write_text("payload", encoding="utf-8")
    archiver = session_archiver.SessionArchiver(
        session_dir,
        tmp_path / "network",
        tmp_path / "backup",
        manifest_path=session_dir / "launcher_metadata" / "session_archiver_manifest.json",
        enable_backup_copy=False,
    )
    copy_attempts = 0
    copy_with_temp = archiver._copy_with_temp

    def fail_first_two_copies(src, dest):
        nonlocal copy_attempts
        copy_attempts += 1
        if copy_attempts <= 2:
            raise OSError("transient copy failure")
        copy_with_temp(src, dest)

    monkeypatch.setattr(archiver, "_copy_with_temp", fail_first_two_copies)

    archiver._process_single_file(source, Path("file.txt"), network_allowed=True)

    assert archiver.max_retries == 2
    assert copy_attempts == 3
    assert (tmp_path / "network" / "file.txt").read_text(encoding="utf-8") == "payload"


def test_session_archiver_processes_launcher_metadata_last(tmp_path):
    session_dir = tmp_path / "session"
    metadata_dir = session_dir / "launcher_metadata"
    metadata_dir.mkdir(parents=True)
    (session_dir / "first.dat").write_bytes(b"first")
    (metadata_dir / "input_parameters.json").write_text("{}", encoding="utf-8")
    (metadata_dir / "resource_usage.json").write_text("[]", encoding="utf-8")
    (metadata_dir / "launcher.log").write_text("started", encoding="utf-8")
    (session_dir / "last.dat").write_bytes(b"last")
    archiver = session_archiver.SessionArchiver(
        session_dir,
        tmp_path / "network",
        tmp_path / "backup",
        manifest_path=metadata_dir / "session_archiver_manifest.json",
    )

    paths = [
        path.relative_to(session_dir).as_posix()
        for path in archiver._iter_session_files()
    ]

    assert paths[:2] == ["first.dat", "last.dat"]
    assert paths[2:] == [
        "launcher_metadata/input_parameters.json",
        "launcher_metadata/resource_usage.json",
        "launcher_metadata/launcher.log",
    ]


def test_session_archiver_transfers_and_verifies(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()

    # Create test files including a nested path
    (session_dir / "file1.txt").write_text("hello world", encoding="utf-8")
    nested_dir = session_dir / "nested"
    nested_dir.mkdir()
    (nested_dir / "file2.bin").write_bytes(b"binary-data")

    params = {
        "session_dir": str(session_dir),
        "network_dir": str(network_dir),
        "backup_dir": str(backup_dir),
        "session_uuid": "session-test",
        "archive_id": "test-modality",
        "include_patterns": ["*.txt", "nested/*"],
        "exclude_patterns": ["*.ignore"],
        "checksum_algo": "sha256",
        "dry_run": False,
        "max_retries": 0,
    }
    param_file = tmp_path / "params.json"
    param_file.write_text(json.dumps(params), encoding="utf-8")

    exit_code = session_archiver.run_post_acquisition(
        str(param_file), overrides={"prompt_func": _default_prompt}
    )
    assert exit_code == 0

    # Files should be copied to the network directory
    assert (network_dir / "file1.txt").read_text(encoding="utf-8") == "hello world"
    assert (network_dir / "nested" / "file2.bin").read_bytes() == b"binary-data"

    # Original files remain in place; backups receive copies
    assert (session_dir / "file1.txt").exists()
    assert (session_dir / "nested" / "file2.bin").exists()
    assert (backup_dir / "file1.txt").exists()
    assert (backup_dir / "nested" / "file2.bin").exists()

    # Manifest should record successful transfers
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    rel_paths = {"file1.txt", "nested/file2.bin"}
    assert set(manifest["files"].keys()) == rel_paths
    for meta in manifest["files"].values():
        assert meta["status"] == "complete"
        assert Path(meta["network_path"]).exists()
        assert Path(meta["backup_path"]).exists()
        assert meta["checksum"]
        assert meta["network_copy"] is True
        assert meta["backup_copy"] is True

    summary = manifest["archive_summary"]
    assert manifest["manifest_version"] == 2
    assert manifest["session_uuid"] == "session-test"
    assert manifest["archive_id"] == "test-modality"
    assert summary["status"] == "network_complete"
    assert summary["network_selected_files"] == 2
    assert summary["network_verified_files"] == 2
    assert summary["network_failed_files"] == 0

    run_manifests = _destination_manifests(network_dir)
    assert len(run_manifests) == 1
    network_manifest = json.loads(run_manifests[0].read_text(encoding="utf-8"))
    assert network_manifest == manifest
    assert not (
        network_dir / "launcher_metadata" / "session_archiver_manifest.json"
    ).exists()
    assert not list(run_manifests[0].parent.glob(".manifest_*.json"))


def test_session_archiver_skips_network_when_confirmation_declined(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()

    (session_dir / "file.txt").write_text("payload", encoding="utf-8")

    params = {
        "session_dir": str(session_dir),
        "network_dir": str(network_dir),
        "backup_dir": str(backup_dir),
        "session_uuid": "session-test",
        "archive_id": "test-modality",
    }
    param_file = tmp_path / "params.json"
    param_file.write_text(json.dumps(params), encoding="utf-8")

    responses = iter(
        [
            str(network_dir),
            str(backup_dir),
            "no",  # disable network transfer
            "yes",  # keep backup transfer enabled
        ]
    )

    def prompt_stub(prompt, default):
        try:
            return next(responses)
        except StopIteration:
            return default

    exit_code = session_archiver.run_post_acquisition(
        str(param_file), overrides={"prompt_func": prompt_stub}
    )
    assert exit_code == 0

    # Network directory should not be created when transfer is declined
    assert not network_dir.exists()

    # Original file remains alongside the backup copy
    assert (session_dir / "file.txt").exists()
    assert (backup_dir / "file.txt").read_text(encoding="utf-8") == "payload"

    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["files"]["file.txt"]
    assert entry["status"] == "complete"
    assert entry["network_copy"] is False
    assert entry["backup_copy"] is True
    assert "network_path" not in entry
    assert Path(entry["backup_path"]).exists()
    assert manifest["archive_summary"]["status"] == "network_disabled"
    assert not _destination_manifests(network_dir)


def test_session_archiver_handles_locked_file(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows-specific locking behavior")
    win32file = pytest.importorskip("win32file")
    win32con = pytest.importorskip("win32con")

    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()

    locked_file = session_dir / "launcher.log"
    locked_file.write_text("log data", encoding="utf-8")
    handle = win32file.CreateFile(
        str(locked_file),
        win32con.GENERIC_READ | win32con.GENERIC_WRITE,
        win32con.FILE_SHARE_READ,
        None,
        win32con.OPEN_EXISTING,
        win32con.FILE_ATTRIBUTE_NORMAL,
        None,
    )

    params = {
        "session_dir": str(session_dir),
        "network_dir": str(network_dir),
        "backup_dir": str(backup_dir),
        "session_uuid": "session-test",
        "archive_id": "test-modality",
    }
    param_file = tmp_path / "params.json"
    param_file.write_text(json.dumps(params), encoding="utf-8")

    responses = iter(
        [
            str(network_dir),
            str(backup_dir),
            "yes",
            "yes",
        ]
    )

    def prompt_stub(prompt, default):
        try:
            return next(responses)
        except StopIteration:
            return default

    try:
        exit_code = session_archiver.run_post_acquisition(
            str(param_file), overrides={"prompt_func": prompt_stub}
        )
    finally:
        win32file.CloseHandle(handle)

    assert exit_code == 0

    # The network copy should succeed even though the original is locked
    assert (network_dir / "launcher.log").read_text(encoding="utf-8") == "log data"

    # Original file remains in place because it could not be moved
    assert (session_dir / "launcher.log").exists()
    assert (backup_dir / "launcher.log").exists()

    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["files"]["launcher.log"]
    assert entry["status"] == "complete"
    assert entry["network_copy"] is True
    assert entry["backup_copy"] is True
    assert "network_path" in entry
    assert "backup_error" not in entry


def test_session_archiver_always_includes_instrument_json_with_routing_manifest(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()

    # Files present in session root.
    (session_dir / "instrument.json").write_text("{\"instrument\": true}\n", encoding="utf-8")
    (session_dir / "file.txt").write_text("payload\n", encoding="utf-8")

    # Routing manifest deliberately omits instrument.json.
    routing_manifest_path = session_dir / "launcher_metadata" / "routing_manifest.json"
    routing_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    routing_manifest_path.write_text(
        json.dumps({"entries": [{"files": ["file.txt"]}]}),
        encoding="utf-8",
    )

    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"

    archiver = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        routing_manifest_path=routing_manifest_path,
        include_patterns=["*"],
        exclude_patterns=[],
        dry_run=False,
        skip_completed=False,
        enable_network_copy=True,
        enable_backup_copy=False,
    )

    network_dir.mkdir(parents=True, exist_ok=True)
    archiver.run()

    # instrument.json must be copied to network despite being omitted from routing manifest.
    assert (network_dir / "instrument.json").exists()
    assert (network_dir / "instrument.json").read_text(encoding="utf-8").strip() == '{"instrument": true}'


def test_missing_routed_file_prevents_final_manifest(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    (session_dir / "present.dat").write_bytes(b"data")
    routing_manifest = session_dir / "launcher_metadata" / "routing_manifest.json"
    routing_manifest.parent.mkdir()
    routing_manifest.write_text(
        json.dumps(
            {"entries": [{"files": ["present.dat", "missing.meta"]}]}
        ),
        encoding="utf-8",
    )

    result = session_archiver.run_post_acquisition(
        {
            "session_dir": str(session_dir),
            "network_dir": str(network_dir),
            "backup_dir": str(backup_dir),
            "session_uuid": "session-test",
            "archive_id": "test-modality",
            "routing_manifest": str(routing_manifest),
            "copy_to_backup": False,
            "prompt_func": _default_prompt,
        }
    )

    assert result == 3
    local_manifest = json.loads(
        (session_dir / "launcher_metadata" / "session_archiver_manifest.json").read_text(
            encoding="utf-8"
        )
    )
    missing = local_manifest["files"]["missing.meta"]
    assert missing["status"] == "error"
    assert missing["network_copy"] is True
    assert missing["backup_copy"] is False
    assert missing["network_path"] == str(network_dir / "missing.meta")
    assert local_manifest["archive_summary"]["status"] == "failed"
    assert local_manifest["archive_summary"]["network_failed_files"] == 1
    destination_manifests = _destination_manifests(network_dir)
    assert len(destination_manifests) == 1
    assert json.loads(destination_manifests[0].read_text(encoding="utf-8"))[
        "archive_summary"
    ]["status"] == "failed"


def test_network_copy_failure_records_intent_and_prevents_final_manifest(
    tmp_path, monkeypatch
):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    (session_dir / "file.dat").write_bytes(b"data")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    archiver = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        max_retries=0,
    )

    def fail_copy(*_args, **_kwargs):
        raise OSError("network unavailable")

    monkeypatch.setattr(archiver, "_copy_with_temp", fail_copy)
    archiver.run()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["files"]["file.dat"]
    assert entry["status"] == "error"
    assert entry["network_copy"] is True
    assert entry["backup_copy"] is False
    assert entry["network_path"] == str(network_dir / "file.dat")
    assert manifest["archive_summary"]["status"] == "failed"
    assert archiver.network_run_manifest_path is not None
    destination_manifest = json.loads(
        archiver.network_run_manifest_path.read_text(encoding="utf-8")
    )
    assert destination_manifest["archive_summary"]["status"] == "failed"


def test_backup_only_failure_does_not_block_network_completion(tmp_path, monkeypatch):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    (session_dir / "network.dat").write_bytes(b"network")
    (session_dir / "backup-only.txt").write_text("backup", encoding="utf-8")
    routing_manifest = session_dir / "launcher_metadata" / "routing_manifest.json"
    routing_manifest.parent.mkdir()
    routing_manifest.write_text(
        json.dumps({"entries": [{"files": ["network.dat"]}]}),
        encoding="utf-8",
    )
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    archiver = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        routing_manifest_path=routing_manifest,
        enable_backup_copy=True,
        max_retries=0,
    )
    original_process = archiver._process_single_file

    def process_or_fail(source, rel_path, *, network_allowed=True):
        if rel_path.as_posix() == "backup-only.txt":
            raise OSError("backup unavailable")
        return original_process(source, rel_path, network_allowed=network_allowed)

    monkeypatch.setattr(archiver, "_process_single_file", process_or_fail)
    archiver.run()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["files"]["backup-only.txt"]["network_copy"] is False
    assert manifest["archive_summary"]["status"] == "network_complete"
    assert archiver.network_run_manifest_path is not None
    assert json.loads(
        archiver.network_run_manifest_path.read_text(encoding="utf-8")
    )["archive_summary"]["status"] == "network_complete"


def test_rerun_completes_pending_backup_from_verified_destination(
    tmp_path, monkeypatch
):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    source = session_dir / "file.dat"
    source.write_bytes(b"data")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"

    first = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        session_uuid="session-1",
        archive_id="test",
        max_retries=0,
    )
    monkeypatch.setattr(
        first,
        "_copy_to_backup",
        lambda *_args: (_ for _ in ()).throw(PermissionError("source locked")),
    )
    first.run()

    first_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert first_manifest["files"]["file.dat"]["status"] == "pending_backup"
    assert first.network_complete is True
    source.unlink()

    second = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        session_uuid="session-1",
        archive_id="test",
        max_retries=0,
    )
    second.run()

    assert (backup_dir / "file.dat").read_bytes() == b"data"
    assert second.verified == 1
    assert second.deferred == 0
    second_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = second_manifest["files"]["file.dat"]
    assert entry["status"] == "complete"
    assert entry["backup_copy"] is True
    assert entry["backup_path"] == str(backup_dir / "file.dat")


def test_dry_run_does_not_publish_network_completion(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    (session_dir / "file.dat").write_bytes(b"data")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    archiver = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        dry_run=True,
    )

    archiver.run()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["archive_summary"]["status"] == "dry_run"
    assert manifest["archive_summary"]["network_failed_files"] == 0
    assert archiver.failed == 0
    assert archiver.network_run_manifest_path is not None
    assert not archiver.network_run_manifest_path.exists()
    assert not _destination_manifests(network_dir)


def test_dry_run_returns_success_without_copying_files(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    (session_dir / "file.dat").write_bytes(b"data")

    exit_code = session_archiver.run_post_acquisition(
        {
            "session_dir": str(session_dir),
            "network_dir": str(network_dir),
            "backup_dir": str(backup_dir),
            "session_uuid": "session-test",
            "archive_id": "test-modality",
            "dry_run": True,
            "copy_to_backup": False,
            "prompt_func": _default_prompt,
        }
    )

    assert exit_code == 0
    assert not (network_dir / "file.dat").exists()


def test_archive_id_defaults_to_participant_id(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    (session_dir / "file.dat").write_bytes(b"data")

    exit_code = session_archiver.run_post_acquisition(
        {
            "session_dir": str(session_dir),
            "network_dir": str(network_dir),
            "backup_dir": str(backup_dir),
            "session_uuid": "session-test",
            "participant_id": "behavior",
            "dry_run": True,
            "copy_to_backup": False,
            "prompt_func": _default_prompt,
        }
    )

    manifest = json.loads(
        (session_dir / "launcher_metadata" / "session_archiver_manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert exit_code == 0
    assert manifest["archive_id"] == "behavior"


def test_archive_identity_is_required(tmp_path):
    session_dir = tmp_path / "session"
    session_dir.mkdir()

    exit_code = session_archiver.run_post_acquisition(
        {
            "session_dir": str(session_dir),
            "network_dir": str(tmp_path / "network"),
            "backup_dir": str(tmp_path / "backup"),
            "prompt_func": _default_prompt,
        }
    )

    assert exit_code == 2


def test_atomic_manifest_write_retries_without_deleting_existing(
    tmp_path, monkeypatch
):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    archiver = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_network_copy=False,
    )
    destination = tmp_path / "destination.json"
    destination.write_text('{"state": "old"}', encoding="utf-8")
    archiver._manifest = {"state": "new"}
    original_replace = Path.replace
    attempts = 0

    def transient_replace(source, target):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            assert destination.read_text(encoding="utf-8") == '{"state": "old"}'
            raise PermissionError("temporarily locked")
        return original_replace(source, target)

    monkeypatch.setattr(Path, "replace", transient_replace)
    monkeypatch.setattr(session_archiver.time, "sleep", lambda _seconds: None)

    archiver._write_manifest_atomic(destination)

    assert attempts == 3
    assert json.loads(destination.read_text(encoding="utf-8")) == {"state": "new"}
    assert not list(tmp_path.glob(".manifest_*.json"))


def test_final_manifest_failure_reports_manual_recovery_paths(tmp_path, monkeypatch):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    (session_dir / "file.dat").write_bytes(b"data")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    archiver = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    original_replace = Path.replace

    def fail_final_destination_replace(source, target):
        target_path = Path(target)
        if (
            target_path.parent == archiver.network_metadata_dir
            and target_path.exists()
        ):
            raise PermissionError("destination manifest locked")
        return original_replace(source, target)

    monkeypatch.setattr(Path, "replace", fail_final_destination_replace)
    monkeypatch.setattr(session_archiver.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError) as error:
        archiver.run()

    assert archiver.network_run_manifest_path is not None
    message = str(error.value)
    assert "All selected files were archived successfully" in message
    assert f"copy {manifest_path}" in message
    assert f"to {archiver.network_run_manifest_path}" in message
    assert archiver.network_complete is False
    assert json.loads(manifest_path.read_text(encoding="utf-8"))[
        "archive_summary"
    ]["status"] == "network_complete"
    assert json.loads(
        archiver.network_run_manifest_path.read_text(encoding="utf-8")
    )["archive_summary"]["status"] == "in_progress"
    assert not list(archiver.network_metadata_dir.glob(".manifest_*.json"))


def test_failed_retry_preserves_latest_success_and_records_failed_run(
    tmp_path, monkeypatch
):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    (session_dir / "file.dat").write_bytes(b"data")
    local_manifest_path = (
        session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    )

    first = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=local_manifest_path,
        enable_backup_copy=False,
    )
    first.run()
    assert first.network_run_manifest_path is not None
    first_run_path = first.network_run_manifest_path
    latest_success = first_run_path.read_bytes()

    second = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=local_manifest_path,
        enable_backup_copy=False,
        skip_completed=False,
        max_retries=0,
    )

    def fail_copy(*_args, **_kwargs):
        raise OSError("retry failed")

    monkeypatch.setattr(second, "_copy_with_temp", fail_copy)
    second.run()

    manifest = json.loads(local_manifest_path.read_text(encoding="utf-8"))
    assert "launcher_metadata/session_archiver_manifest.json" not in manifest["files"]
    assert manifest["archive_summary"]["status"] == "failed"
    assert first_run_path.read_bytes() == latest_success
    run_statuses = {
        json.loads(path.read_text(encoding="utf-8"))["archive_summary"]["status"]
        for path in _destination_manifests(network_dir)
    }
    assert run_statuses == {"network_complete", "failed"}


def test_rerun_verifies_intact_destination_without_copying(tmp_path, monkeypatch):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    source = session_dir / "file.dat"
    source.write_bytes(b"data")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"

    first = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    first.run()

    second = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    monkeypatch.setattr(
        second,
        "_copy_with_temp",
        lambda *_args, **_kwargs: pytest.fail("intact archive should not be recopied"),
    )
    second.run()

    assert second.successful == 0
    assert second.verified == 1
    assert second.failed == 0
    assert second.network_complete is True


def test_rerun_repairs_deleted_destination_from_local_source(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    source = session_dir / "file.dat"
    source.write_bytes(b"data")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"

    first = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    first.run()
    (network_dir / "file.dat").unlink()

    second = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    second.run()

    assert (network_dir / "file.dat").read_bytes() == b"data"
    assert second.successful == 1
    assert second.verified == 0
    assert second.network_complete is True


def test_destination_manifest_remains_authoritative_without_local_source(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    source = session_dir / "file.dat"
    source.write_bytes(b"data")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"

    first = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    first.run()
    source.unlink()

    second = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    second.run()

    assert second.successful == 0
    assert second.verified == 1
    assert second.failed == 0
    assert second.network_complete is True
    assert second.network_run_manifest_path is not None
    destination_manifest = json.loads(
        second.network_run_manifest_path.read_text(encoding="utf-8")
    )
    assert "file.dat" in destination_manifest["files"]


def test_corrupt_local_journal_does_not_block_authoritative_destination(
    tmp_path, monkeypatch
):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    source = session_dir / "file.dat"
    source.write_bytes(b"data")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"

    first = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    first.run()
    manifest_path.write_text("{invalid", encoding="utf-8")

    second = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    monkeypatch.setattr(
        second,
        "_copy_with_temp",
        lambda *_args, **_kwargs: pytest.fail(
            "authoritative destination should be verified without recopying"
        ),
    )
    second.run()

    assert second.verified == 1
    assert second.network_complete is True


def test_missing_destination_is_repaired_from_backup_without_local_source(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    source = session_dir / "file.dat"
    source.write_bytes(b"data")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"

    first = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        session_uuid="session-1",
        archive_id="test",
    )
    first.run()
    source.unlink()
    (network_dir / "file.dat").unlink()

    second = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        session_uuid="session-1",
        archive_id="test",
    )
    second.run()

    assert (network_dir / "file.dat").read_bytes() == b"data"
    assert second.successful == 1
    assert second.failed == 0
    assert second.network_complete is True


def test_completed_destination_history_supports_source_less_rerun(
    tmp_path,
):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    source = session_dir / "file.dat"
    source.write_bytes(b"data")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"

    first = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        session_uuid="session-1",
        archive_id="test",
    )
    first.run()
    source.unlink()

    second = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        session_uuid="session-1",
        archive_id="test",
    )
    second.run()

    assert (network_dir / "file.dat").read_bytes() == b"data"
    assert second.verified == 1
    assert second.network_complete is True
    assert len(_destination_manifests(network_dir)) == 2
    assert not (
        network_dir / "launcher_metadata" / "session_archiver_manifest.json"
    ).exists()
    local_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert local_manifest["archive_summary"]["status"] == "network_complete"


def test_matching_incomplete_local_journal_recovers_without_source(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    network_dir.mkdir()
    destination = network_dir / "file.dat"
    destination.write_bytes(b"data")
    run_id = "20261202T120000000000Z_test"
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    manifest_path.parent.mkdir()
    incomplete_manifest = {
        "manifest_version": 2,
        "session_uuid": "session-1",
        "archive_id": "test",
        "run_id": run_id,
        "files": {
            "file.dat": {
                "status": "complete",
                "network_copy": True,
                "backup_copy": False,
                "checksum": hashlib.sha256(b"data").hexdigest(),
                "network_path": str(destination),
            }
        },
        "archive_summary": {"status": "in_progress"},
    }
    manifest_path.write_text(json.dumps(incomplete_manifest), encoding="utf-8")
    destination_run_manifest = (
        network_dir
        / "launcher_metadata"
        / f"session_archiver_manifest_{run_id}.json"
    )
    destination_run_manifest.parent.mkdir()
    destination_run_manifest.write_text(
        json.dumps(incomplete_manifest), encoding="utf-8"
    )

    archiver = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    archiver.run()

    assert archiver.verified == 1
    assert archiver.failed == 0
    assert archiver.network_complete is True
    assert archiver.network_run_manifest_path is not None
    destination_manifest = json.loads(
        archiver.network_run_manifest_path.read_text(encoding="utf-8")
    )
    assert destination_manifest["files"]["file.dat"]["status"] == "complete"


def test_interrupted_run_leaves_destination_in_progress_manifest(tmp_path, monkeypatch):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    archiver = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    monkeypatch.setattr(
        archiver,
        "_iter_session_files",
        lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    with pytest.raises(KeyboardInterrupt):
        archiver.run()

    assert archiver.network_run_manifest_path is not None
    destination_manifest = json.loads(
        archiver.network_run_manifest_path.read_text(encoding="utf-8")
    )
    assert destination_manifest["run_id"] == archiver._manifest["run_id"]
    assert destination_manifest["archive_summary"]["status"] == "in_progress"


def test_unidentified_destination_manifest_is_not_adopted_as_history(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    network_dir.mkdir()
    (session_dir / "new.dat").write_bytes(b"new")
    old_file = network_dir / "old.dat"
    old_file.write_bytes(b"old")
    destination_manifest = (
        network_dir
        / "launcher_metadata"
        / "session_archiver_manifest_20261202T120000000000Z_test.json"
    )
    destination_manifest.parent.mkdir()
    destination_manifest.write_text(
        json.dumps(
            {
                "files": {
                    "old.dat": {
                        "status": "complete",
                        "network_copy": True,
                        "checksum": "untrusted",
                        "network_path": str(old_file),
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    local_manifest = session_dir / "launcher_metadata" / "session_archiver_manifest.json"

    archiver = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=local_manifest,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    archiver.run()

    unidentified = json.loads(destination_manifest.read_text(encoding="utf-8"))
    assert set(unidentified["files"]) == {"old.dat"}
    assert archiver.network_run_manifest_path is not None
    published = json.loads(
        archiver.network_run_manifest_path.read_text(encoding="utf-8")
    )
    assert set(published["files"]) == {"new.dat"}
    assert old_file.read_bytes() == b"old"
    assert archiver.network_complete is True


def test_rerun_replaces_archived_file_when_local_source_changed(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    source = session_dir / "file.dat"
    source.write_bytes(b"version-one")
    manifest_path = session_dir / "launcher_metadata" / "session_archiver_manifest.json"

    first = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    first.run()
    source.write_bytes(b"version-two")

    second = session_archiver.SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        enable_backup_copy=False,
        session_uuid="session-1",
        archive_id="test",
    )
    second.run()

    assert (network_dir / "file.dat").read_bytes() == b"version-two"
    assert second.successful == 1
    assert second.verified == 0
    assert second.network_complete is True


@pytest.mark.parametrize(
    ("state", "description", "warns_about_overwrite"),
    [
        (
            session_archiver._DESTINATION_UNIDENTIFIED,
            "The destination already has archived files.",
            True,
        ),
        (
            session_archiver._DESTINATION_DIFFERENT,
            "The destination appears to already have archived data from a different session.",
            True,
        ),
        (
            session_archiver._DESTINATION_SAME,
            "The destination has files already archived from this session.",
            True,
        ),
    ],
)
def test_existing_destination_prompts(state, description, warns_about_overwrite):
    message = session_archiver._existing_destination_prompt(state)

    assert description in message
    assert ("Existing data could be overwritten" in message) is warns_about_overwrite
    if state == session_archiver._DESTINATION_SAME:
        assert "Unchanged files will be verified and skipped" in message
        assert "changed files will replace existing destination files" in message
    assert message.endswith("Are you sure you want to proceed? y/N")


def test_destination_classification_uses_archive_identity(tmp_path):
    network_dir = tmp_path / "network"
    network_dir.mkdir()
    assert session_archiver._classify_destination(
        network_dir, session_uuid="session-1", archive_id="behavior"
    ) == session_archiver._DESTINATION_EMPTY

    (network_dir / "orphan.dat").write_bytes(b"data")
    assert session_archiver._classify_destination(
        network_dir, session_uuid="session-1", archive_id="behavior"
    ) == session_archiver._DESTINATION_UNIDENTIFIED

    destination_manifest = (
        network_dir
        / "launcher_metadata"
        / "session_archiver_manifest_20261202T120000000000Z_test.json"
    )
    destination_manifest.parent.mkdir()
    destination_manifest.write_text(
        json.dumps({"session_uuid": "session-other", "archive_id": "behavior"}),
        encoding="utf-8",
    )
    assert session_archiver._classify_destination(
        network_dir, session_uuid="session-1", archive_id="behavior"
    ) == session_archiver._DESTINATION_DIFFERENT

    destination_manifest.write_text(
        json.dumps({"session_uuid": "session-1", "archive_id": "behavior"}),
        encoding="utf-8",
    )
    assert session_archiver._classify_destination(
        network_dir, session_uuid="session-1", archive_id="behavior"
    ) == session_archiver._DESTINATION_SAME


def test_nonempty_unidentified_destination_defaults_to_cancel_without_mutation(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    network_dir.mkdir()
    (session_dir / "file.dat").write_bytes(b"new")
    existing = network_dir / "file.dat"
    existing.write_bytes(b"existing")
    prompts = []

    def decline_existing_destination(prompt, default):
        prompts.append(prompt)
        if "Are you sure you want to proceed?" in prompt:
            return "no"
        return default

    result = session_archiver.run_post_acquisition(
        {
            "session_dir": str(session_dir),
            "network_dir": str(network_dir),
            "backup_dir": str(backup_dir),
            "session_uuid": "session-new",
            "archive_id": "behavior",
            "copy_to_backup": False,
            "prompt_func": decline_existing_destination,
        }
    )

    assert result == 1
    assert existing.read_bytes() == b"existing"
    assert any("destination already has archived files" in prompt for prompt in prompts)


def test_nonempty_unidentified_destination_can_proceed_after_confirmation(tmp_path):
    session_dir = tmp_path / "session"
    network_dir = tmp_path / "network"
    backup_dir = tmp_path / "backup"
    session_dir.mkdir()
    network_dir.mkdir()
    (session_dir / "file.dat").write_bytes(b"new")
    existing = network_dir / "file.dat"
    existing.write_bytes(b"existing")

    def approve_existing_destination(prompt, default):
        if "Are you sure you want to proceed?" in prompt:
            return "yes"
        return default

    result = session_archiver.run_post_acquisition(
        {
            "session_dir": str(session_dir),
            "network_dir": str(network_dir),
            "backup_dir": str(backup_dir),
            "session_uuid": "session-new",
            "archive_id": "behavior",
            "copy_to_backup": False,
            "prompt_func": approve_existing_destination,
        }
    )

    assert result == 0
    assert existing.read_bytes() == b"new"
