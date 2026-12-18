"""Tests for generic filesystem and TCP pipeline checkpoints."""

from __future__ import annotations

import json
import io
import logging
import os
from pathlib import Path
import socket
import threading
import time

import pytest

from openscope_experimental_launcher.utils import checkpoint_sync
from openscope_experimental_launcher.utils.session_sync import JsonChannel


LOGGER = logging.getLogger(__name__)


def _settings(participant: str, *, coordination: str, **overrides):
    value = {
        "coordination": coordination,
        "checkpoint_id": "archive_complete",
        "participant_id": participant,
        "expected_participants": ["master", "slave"],
    }
    value.update(overrides)
    return value


def _params(**overrides):
    value = {"session_uuid": "session-1"}
    value.update(overrides)
    return value


def _reserve_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _thread_call(results, key, function):
    def run():
        try:
            results[key] = function()
        except Exception as exc:  # pragma: no cover - asserted by callers
            results[key] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_config_precedence_and_defaults():
    config = checkpoint_sync.CheckpointConfig.resolve(
        _settings(
            "master",
            coordination=r"\\server\share\coordination",
            timeout_seconds=30,
        ),
        defaults={"timeout_seconds": 120, "retry_interval_seconds": 7},
        launcher_params=_params(),
    )

    assert config.timeout_seconds == 30
    assert config.retry_interval_seconds == 7
    assert config.on_partner_failure == "fail"
    assert config.expected_participants == ("master", "slave")
    assert config.uses_tcp is False


def test_tcp_continuation_prompt_defaults_to_every_operator():
    port = _reserve_port()
    master = checkpoint_sync.CheckpointConfig.resolve(
        _settings("master", coordination="tcp"),
        defaults=None,
        launcher_params=_params(
            session_sync_role="master",
            session_sync_bind_host="127.0.0.1",
            session_sync_port=port,
        ),
    )
    slave = checkpoint_sync.CheckpointConfig.resolve(
        _settings("slave", coordination="tcp", prompt_to_continue=True),
        defaults=None,
        launcher_params=_params(
            session_sync_role="slave",
            session_sync_master_host="127.0.0.1",
            session_sync_port=port,
        ),
    )

    assert master.prompt_to_continue is True
    assert slave.prompt_to_continue is True


def test_coordination_defaults_to_tcp():
    config = checkpoint_sync.CheckpointConfig.resolve(
        {
            "checkpoint_id": "archive_complete",
            "participant_id": "master",
            "expected_participants": ["master", "slave"],
        },
        defaults=None,
        launcher_params=_params(
            session_sync_role="master",
            session_sync_port=1234,
        ),
    )

    assert config.coordination == "tcp"
    assert config.uses_tcp is True


@pytest.mark.parametrize(
    ("settings", "params", "message"),
    [
        (
            _settings("other", coordination="tcp"),
            _params(session_sync_role="master", session_sync_port=1234),
            "is not in expected_participants",
        ),
        (
            _settings("master", coordination="tcp", expected_participants=["master", "master"]),
            _params(session_sync_role="master", session_sync_port=1234),
            "unique values",
        ),
        (
            _settings("master", coordination="tcp"),
            _params(session_sync_role="unknown", session_sync_port=1234),
            "requires role",
        ),
        (
            _settings("slave", coordination="tcp"),
            _params(session_sync_role="slave", session_sync_port=1234),
            "requires master_host",
        ),
        (
            _settings("master", coordination="tcp", on_partner_failure="ignore"),
            _params(session_sync_role="master", session_sync_port=1234),
            "must be 'fail' or 'continue'",
        ),
    ],
)
def test_invalid_config_is_rejected(settings, params, message):
    with pytest.raises(checkpoint_sync.CheckpointConfigurationError, match=message):
        checkpoint_sync.CheckpointConfig.resolve(
            settings, defaults=None, launcher_params=params
        )


def test_filesystem_checkpoint_waits_for_all_participants(tmp_path):
    results = {}
    common = {
        "coordination": str(tmp_path),
        "timeout_seconds": 2,
        "retry_interval_seconds": 0.01,
    }

    master_thread = _thread_call(
        results,
        "master",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings("master", **common),
            defaults=None,
            launcher_params=_params(),
            module_path="session_archiver",
            module_success=True,
            logger=LOGGER,
        ),
    )
    time.sleep(0.05)
    assert master_thread.is_alive()

    slave_thread = _thread_call(
        results,
        "slave",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings("slave", **common),
            defaults=None,
            launcher_params=_params(),
            module_path="session_archiver",
            module_success=True,
            logger=LOGGER,
        ),
    )
    master_thread.join(3)
    slave_thread.join(3)

    assert results["master"].checkpoint_success is True
    assert results["slave"].checkpoint_success is True
    checkpoint_dir = tmp_path / "session-1" / "archive_complete"
    assert {path.name for path in checkpoint_dir.glob("*.json")} == {
        "master.json",
        "slave.json",
    }
    assert not list(checkpoint_dir.glob("*.tmp"))


def test_filesystem_partner_failure_policy_is_local(tmp_path):
    results = {}
    common = {
        "coordination": str(tmp_path),
        "timeout_seconds": 2,
        "retry_interval_seconds": 0.01,
    }
    threads = [
        _thread_call(
            results,
            "master",
            lambda: checkpoint_sync.synchronize_checkpoint(
                _settings("master", on_partner_failure="continue", **common),
                defaults=None,
                launcher_params=_params(),
                module_path="archive",
                module_success=True,
                logger=LOGGER,
            ),
        ),
        _thread_call(
            results,
            "slave",
            lambda: checkpoint_sync.synchronize_checkpoint(
                _settings("slave", **common),
                defaults=None,
                launcher_params=_params(),
                module_path="archive",
                module_success=False,
                logger=LOGGER,
            ),
        ),
    ]
    for thread in threads:
        thread.join(3)

    assert results["master"].partner_failures == ("slave",)
    assert results["master"].checkpoint_success is True
    assert results["slave"].local_success is False
    assert results["slave"].checkpoint_success is False


def test_filesystem_checkpoint_times_out_with_missing_participants(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    with pytest.raises(TimeoutError, match="missing participants: slave"):
        checkpoint_sync.synchronize_checkpoint(
            _settings(
                "master",
                coordination=str(tmp_path),
                timeout_seconds=0.05,
                retry_interval_seconds=0.01,
            ),
            defaults=None,
            launcher_params=_params(),
            module_path="archive",
            module_success=True,
            logger=LOGGER,
        )

    wait_messages = [
        record.getMessage()
        for record in caplog.records
        if "Waiting at sync checkpoint" in record.getMessage()
    ]
    assert len(wait_messages) == 1
    assert "checked in: master" in wait_messages[0]
    assert "pending: slave" in wait_messages[0]
    assert "Status checks: 1" in wait_messages[0]


def test_filesystem_rejects_mismatched_report(tmp_path):
    checkpoint_dir = tmp_path / "session-1" / "archive_complete"
    checkpoint_dir.mkdir(parents=True)
    (checkpoint_dir / "slave.json").write_text(
        json.dumps(
            {
                "session_uuid": "wrong-session",
                "checkpoint_id": "archive_complete",
                "participant_id": "slave",
                "expected_participants": ["master", "slave"],
                "module_path": "archive",
                "status": "success",
                "completed_at": "now",
                "machine": "rig",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(checkpoint_sync.CheckpointProtocolError, match="session_uuid"):
        checkpoint_sync.synchronize_checkpoint(
            _settings(
                "master",
                coordination=str(tmp_path),
                timeout_seconds=1,
                retry_interval_seconds=0.01,
            ),
            defaults=None,
            launcher_params=_params(),
            module_path="archive",
            module_success=True,
            logger=LOGGER,
        )


def test_filesystem_allows_different_modules_at_same_named_checkpoint(tmp_path):
    checkpoint_dir = tmp_path / "session-1" / "archive_complete"
    checkpoint_dir.mkdir(parents=True)
    (checkpoint_dir / "slave.json").write_text(
        json.dumps(
            {
                "session_uuid": "session-1",
                "checkpoint_id": "archive_complete",
                "participant_id": "slave",
                "expected_participants": ["master", "slave"],
                "module_path": "different_module",
                "status": "success",
                "completed_at": "now",
                "machine": "rig",
            }
        ),
        encoding="utf-8",
    )

    outcome = checkpoint_sync.synchronize_checkpoint(
        _settings(
            "master",
            coordination=str(tmp_path),
            timeout_seconds=1,
            retry_interval_seconds=0.01,
        ),
        defaults=None,
        launcher_params=_params(),
        module_path="archive",
        module_success=True,
        logger=LOGGER,
    )

    assert outcome.checkpoint_success is True
    assert outcome.reports["master"].module_path == "archive"
    assert outcome.reports["slave"].module_path == "different_module"


def test_config_inherits_launcher_identity_and_handshake_participants(tmp_path):
    config = checkpoint_sync.CheckpointConfig.resolve(
        {"coordination": str(tmp_path), "checkpoint_id": "ready"},
        defaults=None,
        launcher_params=_params(
            participant_id="behavior",
            _synchronization_participants=["behavior", "ophys"],
        ),
    )

    assert config.participant_id == "behavior"
    assert config.expected_participants == ("behavior", "ophys")


def test_prompt_to_continue_is_local_and_audited(tmp_path):
    session_folder = tmp_path / "local-session"
    outcome = checkpoint_sync.synchronize_checkpoint(
        {
            "coordination": str(tmp_path / "coordination"),
            "checkpoint_id": "ready",
            "prompt_to_continue": True,
            "timeout_seconds": 2,
            "retry_interval_seconds": 1,
        },
        defaults=None,
        launcher_params=_params(
            participant_id="behavior",
            _synchronization_participants=["behavior", "ophys"],
            output_session_folder=str(session_folder),
        ),
        module_path="handoff",
        module_success=True,
        logger=LOGGER,
        next_step="submit_upload",
        continue_prompt=lambda _checkpoint, pending: pending == ("ophys",),
    )

    assert outcome.checkpoint_success is True
    assert outcome.operator_continued is True
    assert outcome.pending_participants == ("ophys",)
    assert set(outcome.reports) == {"behavior"}
    audit = session_folder / "launcher_metadata" / "synchronization_overrides.jsonl"
    payload = json.loads(audit.read_text(encoding="utf-8"))
    assert payload["checkpoint_id"] == "ready"
    assert payload["pending_participants"] == ["ophys"]
    assert payload["next_step"] == "submit_upload"


def test_continue_confirmation_names_missing_participant_and_next_step():
    message = checkpoint_sync._continue_confirmation_message(
        "data_post_processing",
        ("behavior-videos",),
        "slap2_uploader",
        "master",
    )

    assert "Abandon pending launchers (behavior-videos)" in message
    assert "continue to 'slap2_uploader'" in message
    assert "Normal synchronization will be attempted again" in message
    assert message.endswith("[y/N] ")


def test_slave_confirmation_explains_checkpoint_scoped_local_status():
    message = checkpoint_sync._continue_confirmation_message(
        "archives-complete",
        ("behavior", "behavior-videos"),
        "next-local-step",
        "slave",
    )

    assert "proceed past this checkpoint" in message
    assert "only this launcher's local success status" in message
    assert "other launchers' statuses are unknown" in message
    assert "Normal synchronization will be attempted again" in message
    assert message.endswith("[y/N] ")


def test_release_confirmation_names_risk_and_next_step():
    message = checkpoint_sync._release_continue_confirmation_message(
        "archives-complete",
        ("behavior-videos",),
        "slap2_uploader",
    )

    assert "release acknowledgement from behavior-videos" in message
    assert "continue to 'slap2_uploader'" in message
    assert "may remain blocked or time out" in message
    assert message.endswith("[y/N] ")


def test_prompt_to_continue_does_not_override_local_module_failure(tmp_path):
    outcome = checkpoint_sync.synchronize_checkpoint(
        {
            "coordination": str(tmp_path),
            "checkpoint_id": "ready",
            "participant_id": "behavior",
            "expected_participants": ["behavior", "ophys"],
            "prompt_to_continue": True,
            "timeout_seconds": 1,
            "retry_interval_seconds": 1,
        },
        defaults=None,
        launcher_params=_params(),
        module_path="handoff",
        module_success=False,
        logger=LOGGER,
        continue_prompt=lambda _checkpoint, _pending: True,
    )

    assert outcome.operator_continued is True
    assert outcome.local_success is False
    assert outcome.effective_success is False


def test_tcp_slave_can_start_before_master_and_both_receive_results():
    port = _reserve_port()
    results = {}
    defaults = {"timeout_seconds": 3, "retry_interval_seconds": 0.02}
    slave_params = _params(
        session_sync_role="slave",
        session_sync_master_host="127.0.0.1",
        session_sync_port=port,
    )
    master_params = _params(
        session_sync_role="master",
        session_sync_bind_host="127.0.0.1",
        session_sync_port=port,
    )

    slave_thread = _thread_call(
        results,
        "slave",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings("slave", coordination="tcp"),
            defaults=defaults,
            launcher_params=slave_params,
            module_path="archive",
            module_success=False,
            logger=LOGGER,
        ),
    )
    time.sleep(0.05)
    master_thread = _thread_call(
        results,
        "master",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings("master", coordination="tcp", on_partner_failure="continue"),
            defaults=defaults,
            launcher_params=master_params,
            module_path="archive",
            module_success=True,
            logger=LOGGER,
        ),
    )
    slave_thread.join(5)
    master_thread.join(5)

    assert not isinstance(results["master"], Exception), results["master"]
    assert not isinstance(results["slave"], Exception), results["slave"]
    assert results["master"].partner_failures == ("slave",)
    assert results["master"].checkpoint_success is True
    assert results["slave"].reports["master"].status == "success"
    assert results["slave"].reports["slave"].status == "failure"


def test_reserved_master_socket_is_reused_across_checkpoints():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    defaults = {"timeout_seconds": 3, "retry_interval_seconds": 0.02}
    master_params = _params(
        session_sync_role="master",
        session_sync_bind_host="127.0.0.1",
        session_sync_checkpoint_port=port,
    )
    slave_params = _params(
        session_sync_role="slave",
        session_sync_master_host="127.0.0.1",
        session_sync_checkpoint_port=port,
    )

    try:
        for checkpoint_id in ("first", "second"):
            results = {}
            master_thread = _thread_call(
                results,
                "master",
                lambda checkpoint_id=checkpoint_id: checkpoint_sync.synchronize_checkpoint(
                    {
                        **_settings("master", coordination="tcp"),
                        "checkpoint_id": checkpoint_id,
                    },
                    defaults=defaults,
                    launcher_params=master_params,
                    module_path="master-module",
                    module_success=True,
                    logger=LOGGER,
                    checkpoint_server=server,
                ),
            )
            slave_thread = _thread_call(
                results,
                "slave",
                lambda checkpoint_id=checkpoint_id: checkpoint_sync.synchronize_checkpoint(
                    {
                        **_settings("slave", coordination="tcp"),
                        "checkpoint_id": checkpoint_id,
                    },
                    defaults=defaults,
                    launcher_params=slave_params,
                    module_path="slave-module",
                    module_success=True,
                    logger=LOGGER,
                ),
            )
            master_thread.join(5)
            slave_thread.join(5)

            assert not isinstance(results["master"], Exception), results["master"]
            assert not isinstance(results["slave"], Exception), results["slave"]
            assert results["master"].checkpoint_success is True
            assert results["slave"].checkpoint_success is True
            assert server.fileno() >= 0
    finally:
        server.close()


def test_tcp_master_override_releases_connected_slave_with_incomplete_outcome(
    tmp_path,
):
    port = _reserve_port()
    results = {}
    expected = ["master", "slave", "missing"]
    defaults = {"timeout_seconds": 3, "retry_interval_seconds": 0.02}
    master_params = _params(
        session_sync_role="master",
        session_sync_bind_host="127.0.0.1",
        session_sync_port=port,
        output_session_folder=str(tmp_path / "master-session"),
    )
    slave_params = _params(
        session_sync_role="slave",
        session_sync_master_host="127.0.0.1",
        session_sync_port=port,
    )

    master_thread = _thread_call(
        results,
        "master",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings(
                "master",
                coordination="tcp",
                expected_participants=expected,
            ),
            defaults=defaults,
            launcher_params=master_params,
            module_path="archive",
            module_success=True,
            logger=LOGGER,
            next_step="upload",
            continue_prompt=lambda _checkpoint, pending: pending == ("missing",),
        ),
    )
    slave_thread = _thread_call(
        results,
        "slave",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings(
                "slave",
                coordination="tcp",
                expected_participants=expected,
            ),
            defaults=defaults,
            launcher_params=slave_params,
            module_path="archive",
            module_success=True,
            logger=LOGGER,
        ),
    )
    master_thread.join(5)
    slave_thread.join(5)

    for participant in ("master", "slave"):
        outcome = results[participant]
        assert not isinstance(outcome, Exception), outcome
        assert outcome.operator_continued is True
        assert outcome.pending_participants == ("missing",)
        assert set(outcome.reports) == {"master", "slave"}
        assert outcome.effective_success is True

    audit = (
        tmp_path
        / "master-session"
        / "launcher_metadata"
        / "synchronization_overrides.jsonl"
    )
    payload = json.loads(audit.read_text(encoding="utf-8"))
    assert payload["pending_participants"] == ["missing"]
    assert payload["next_step"] == "upload"


def test_tcp_master_can_override_missing_release_acknowledgement(tmp_path):
    port = _reserve_port()
    results = {}
    release_received = threading.Event()
    defaults = {"timeout_seconds": 3, "retry_interval_seconds": 0.02}
    master_params = _params(
        session_sync_role="master",
        session_sync_bind_host="127.0.0.1",
        session_sync_port=port,
        output_session_folder=str(tmp_path / "master-session"),
    )
    slave_config = checkpoint_sync.CheckpointConfig.resolve(
        _settings("slave", coordination="tcp"),
        defaults=defaults,
        launcher_params=_params(
            session_sync_role="slave",
            session_sync_master_host="127.0.0.1",
            session_sync_port=port,
        ),
    )
    slave_report = checkpoint_sync.CheckpointReport.create(
        slave_config,
        module_path="archive",
        module_success=True,
    )

    def slave_without_release_acknowledgement():
        deadline = time.monotonic() + 2
        while True:
            try:
                sock = socket.create_connection(("127.0.0.1", port), timeout=0.1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        channel = JsonChannel(sock)
        try:
            channel.send(
                {"type": "checkpoint_report", "report": slave_report.to_dict()}
            )
            assert channel.receive(1)["type"] == "report_accepted"
            complete = channel.receive(1)
            assert complete["type"] == "checkpoint_complete"
            channel.send({"type": "checkpoint_ack"})
            assert channel.receive(1)["type"] == "checkpoint_release"
            release_received.set()
        finally:
            channel.close()

    master_thread = _thread_call(
        results,
        "master",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings("master", coordination="tcp"),
            defaults=defaults,
            launcher_params=master_params,
            module_path="archive",
            module_success=True,
            logger=LOGGER,
            next_step="upload",
            continue_prompt=lambda _checkpoint, _participants: (
                release_received.is_set()
            ),
        ),
    )
    slave_thread = _thread_call(
        results, "slave", slave_without_release_acknowledgement
    )
    master_thread.join(5)
    slave_thread.join(5)

    outcome = results["master"]
    assert not isinstance(outcome, Exception), outcome
    assert outcome.checkpoint_success is True
    assert outcome.operator_continued is False
    assert outcome.pending_participants == ()
    assert outcome.unacknowledged_releases == ("slave",)
    assert set(outcome.reports) == {"master", "slave"}

    audit = (
        tmp_path
        / "master-session"
        / "launcher_metadata"
        / "synchronization_overrides.jsonl"
    )
    payload = json.loads(audit.read_text(encoding="utf-8"))
    assert payload["override_type"] == "release_acknowledgement"
    assert payload["unacknowledged_releases"] == ["slave"]
    assert payload["next_step"] == "upload"


def test_tcp_retry_wait_displays_countdown_without_timeout_wording(monkeypatch):
    class InteractiveOutput(io.StringIO):
        def isatty(self):
            return True

    output = InteractiveOutput()
    clock = {"value": 100.0}

    monkeypatch.setattr(checkpoint_sync.sys, "stdout", output)
    monkeypatch.setattr(
        checkpoint_sync.time, "monotonic", lambda: clock["value"]
    )
    monkeypatch.setattr(
        checkpoint_sync.time,
        "sleep",
        lambda seconds: clock.__setitem__("value", clock["value"] + seconds),
    )

    checkpoint_sync._wait_for_tcp_retry(
        checkpoint_id="archives-complete",
        master_host="10.128.53.175",
        port=50091,
        delay_seconds=3,
        deadline=110,
    )

    display = output.getvalue()
    assert "retry 1" in display
    assert "retrying in 3s" in display
    assert "retrying in 2s" in display
    assert "retrying in 1s" in display
    assert "timed out" not in display


def test_tcp_retry_wait_clears_countdown_before_continue_prompt(monkeypatch):
    class InteractiveOutput(io.StringIO):
        def isatty(self):
            return True

    output = InteractiveOutput()
    clock = {"value": 100.0}
    polls = 0

    monkeypatch.setattr(checkpoint_sync.sys, "stdout", output)
    monkeypatch.setattr(
        checkpoint_sync.time, "monotonic", lambda: clock["value"]
    )
    monkeypatch.setattr(
        checkpoint_sync.time,
        "sleep",
        lambda seconds: clock.__setitem__("value", clock["value"] + seconds),
    )

    def continue_poll():
        nonlocal polls
        polls += 1
        if polls == 2:
            print("Confirmation prompt [y/N] ", end="")
            return True
        return False

    continued = checkpoint_sync._wait_for_tcp_retry(
        checkpoint_id="archives-complete",
        master_host="10.128.53.175",
        port=50091,
        delay_seconds=3,
        deadline=110,
        continue_poll=continue_poll,
    )

    assert continued is True
    assert output.getvalue().endswith("Confirmation prompt [y/N] ")


def test_interactive_checkpoint_progress_prints_only_state_changes(monkeypatch):
    class InteractiveOutput(io.StringIO):
        def isatty(self):
            return True

    output = InteractiveOutput()
    monkeypatch.setattr(checkpoint_sync.sys, "stdout", output)
    monkeypatch.setattr(
        checkpoint_sync.shutil,
        "get_terminal_size",
        lambda fallback: os.terminal_size((100, 24)),
    )
    config = checkpoint_sync.CheckpointConfig.resolve(
        _settings("master", coordination="shared", prompt_to_continue=True),
        defaults={"timeout_seconds": 2, "retry_interval_seconds": 0.1},
        launcher_params=_params(),
    )
    progress = checkpoint_sync._WaitProgress(config, LOGGER, None, "next-step")

    progress.update({"master": "failure"})
    progress.update({"master": "failure"})
    progress.update({"master": "failure", "slave": "success"})

    display = output.getvalue()
    assert "\r" not in display
    assert display.count("\n") == 3
    assert "failed: master" in display
    assert "\nPress C to FORCE continue" in display
    assert "FORCE continue past synchronization checkpoint" in display
    assert "abandon pending launchers" in display
    assert "continue to 'next-step'" in display
    progress.finish_line()
    assert output.getvalue().count("\n") == 3


def test_release_progress_prints_only_participant_state_changes(monkeypatch):
    class InteractiveOutput(io.StringIO):
        def isatty(self):
            return True

    output = InteractiveOutput()
    monkeypatch.setattr(checkpoint_sync.sys, "stdout", output)
    config = checkpoint_sync.CheckpointConfig.resolve(
        _settings(
            "master",
            coordination="tcp",
            expected_participants=["master", "slave", "camera"],
            prompt_to_continue=True,
        ),
        defaults=None,
        launcher_params=_params(
            session_sync_role="master",
            session_sync_port=50091,
        ),
    )
    progress = checkpoint_sync._ReleaseWaitProgress(
        config,
        LOGGER,
        lambda _checkpoint, _participants: False,
        ("slave", "camera"),
        "next-step",
    )

    progress.update({"slave", "camera"}, {"slave", "camera"})
    progress.update({"slave", "camera"}, {"slave", "camera"})
    progress.update({"slave", "camera"}, {"slave"})
    progress.update({"camera"}, set())
    progress.update(set(), set())

    display = output.getvalue()
    assert display.count("\n") == 7
    assert "waiting for release acknowledgements" in display
    assert "connected: slave, camera" in display
    assert "disconnected: camera" in display
    assert "acknowledged: slave" in display
    assert "acknowledged: slave, camera" in display
    assert "\nPress C to FORCE continue" in display
    assert "FORCE continue past synchronization checkpoint" in display
    assert "without pending release acknowledgements" in display
    assert "continue to 'next-step'" in display


def test_tcp_slave_resends_failure_report_when_acknowledgement_is_missing():
    port = _reserve_port()
    results = {}
    connections = []
    defaults = {"timeout_seconds": 2, "retry_interval_seconds": 0.02}
    slave_params = _params(
        session_sync_role="slave",
        session_sync_master_host="127.0.0.1",
        session_sync_port=port,
    )
    master_config = checkpoint_sync.CheckpointConfig.resolve(
        _settings("master", coordination="tcp"),
        defaults=defaults,
        launcher_params=_params(
            session_sync_role="master",
            session_sync_bind_host="127.0.0.1",
            session_sync_port=port,
        ),
    )
    master_report = checkpoint_sync.CheckpointReport.create(
        master_config,
        module_path="archive",
        module_success=True,
    )

    def unreliable_master():
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", port))
        server.listen(2)
        try:
            first = JsonChannel(server.accept()[0])
            first_payload = first.receive(1)
            connections.append(first_payload)
            time.sleep(0.15)
            first.close()

            second = JsonChannel(server.accept()[0])
            second_payload = second.receive(1)
            connections.append(second_payload)
            slave_report = second_payload["report"]
            second.send({"type": "report_accepted"})
            second.send(
                {
                    "type": "checkpoint_complete",
                    "reports": {
                        "master": master_report.to_dict(),
                        "slave": slave_report,
                    },
                }
            )
            assert second.receive(1)["type"] == "checkpoint_ack"
            second.send({"type": "checkpoint_release"})
            second.close()
        finally:
            server.close()

    server_thread = _thread_call(results, "server", unreliable_master)
    slave_thread = _thread_call(
        results,
        "slave",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings("slave", coordination="tcp"),
            defaults=defaults,
            launcher_params=slave_params,
            module_path="archive",
            module_success=False,
            logger=LOGGER,
        ),
    )
    server_thread.join(5)
    slave_thread.join(5)

    assert results["server"] is None
    assert results["slave"].local_success is False
    assert len(connections) == 2
    assert connections[0]["report"] == connections[1]["report"]
    assert connections[1]["report"]["status"] == "failure"


def test_tcp_master_times_out_when_slave_never_reports():
    port = _reserve_port()
    with pytest.raises(TimeoutError, match="slave"):
        checkpoint_sync.synchronize_checkpoint(
            _settings(
                "master",
                coordination="tcp",
                timeout_seconds=0.05,
                retry_interval_seconds=0.01,
            ),
            defaults=None,
            launcher_params=_params(
                session_sync_role="master",
                session_sync_bind_host="127.0.0.1",
                session_sync_port=port,
            ),
            module_path="archive",
            module_success=True,
            logger=LOGGER,
        )


def test_tcp_later_checkpoint_retries_while_master_serves_earlier_checkpoint():
    port = _reserve_port()
    results = {}
    defaults = {"timeout_seconds": 5, "retry_interval_seconds": 0.02}
    master_params = _params(
        session_sync_role="master",
        session_sync_bind_host="127.0.0.1",
        session_sync_port=port,
    )
    slave_params = _params(
        session_sync_role="slave",
        session_sync_master_host="127.0.0.1",
        session_sync_port=port,
    )

    later_slave = _thread_call(
        results,
        "later_slave",
        lambda: checkpoint_sync.synchronize_checkpoint(
            {
                **_settings("slave", coordination="tcp"),
                "checkpoint_id": "chk2",
            },
            defaults=defaults,
            launcher_params=slave_params,
            module_path="slave_later_module",
            module_success=True,
            logger=LOGGER,
        ),
    )
    earlier_master = _thread_call(
        results,
        "earlier_master",
        lambda: checkpoint_sync.synchronize_checkpoint(
            {
                **_settings("master", coordination="tcp"),
                "checkpoint_id": "chk1",
            },
            defaults=defaults,
            launcher_params=master_params,
            module_path="master_earlier_module",
            module_success=True,
            logger=LOGGER,
        ),
    )
    time.sleep(0.05)
    earlier_slave = _thread_call(
        results,
        "earlier_slave",
        lambda: checkpoint_sync.synchronize_checkpoint(
            {
                **_settings("slave", coordination="tcp"),
                "checkpoint_id": "chk1",
            },
            defaults=defaults,
            launcher_params=slave_params,
            module_path="slave_earlier_module",
            module_success=True,
            logger=LOGGER,
        ),
    )
    earlier_master.join(5)
    earlier_slave.join(5)
    assert results["earlier_master"].checkpoint_success is True
    assert results["earlier_slave"].checkpoint_success is True

    later_master = _thread_call(
        results,
        "later_master",
        lambda: checkpoint_sync.synchronize_checkpoint(
            {
                **_settings("master", coordination="tcp"),
                "checkpoint_id": "chk2",
            },
            defaults=defaults,
            launcher_params=master_params,
            module_path="master_later_module",
            module_success=True,
            logger=LOGGER,
        ),
    )
    later_master.join(5)
    later_slave.join(5)

    assert results["later_master"].checkpoint_success is True
    assert results["later_slave"].checkpoint_success is True


def test_tcp_slave_override_is_scoped_and_next_checkpoint_synchronizes(tmp_path):
    port = _reserve_port()
    slave_params = _params(
        session_sync_role="slave",
        session_sync_master_host="127.0.0.1",
        session_sync_port=port,
        output_session_folder=str(tmp_path / "slave-session"),
    )
    first = checkpoint_sync.synchronize_checkpoint(
        {
            **_settings("slave", coordination="tcp"),
            "checkpoint_id": "chk1",
        },
        defaults={"timeout_seconds": 2, "retry_interval_seconds": 0.02},
        launcher_params=slave_params,
        module_path="slave_first_module",
        module_success=True,
        logger=LOGGER,
        next_step="slave_between_checkpoints",
        continue_prompt=lambda _checkpoint, _pending: True,
    )

    assert first.operator_continued is True
    assert first.checkpoint_success is True
    assert first.pending_participants == ("master",)
    audit_path = (
        tmp_path
        / "slave-session"
        / "launcher_metadata"
        / "synchronization_overrides.jsonl"
    )
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["coordination_role"] == "slave"
    assert audit["override_scope"] == "current_checkpoint"

    results = {}
    defaults = {"timeout_seconds": 3, "retry_interval_seconds": 0.02}
    slave_thread = _thread_call(
        results,
        "slave",
        lambda: checkpoint_sync.synchronize_checkpoint(
            {
                **_settings("slave", coordination="tcp"),
                "checkpoint_id": "chk2",
            },
            defaults=defaults,
            launcher_params=slave_params,
            module_path="slave_second_module",
            module_success=True,
            logger=LOGGER,
            continue_prompt=lambda _checkpoint, _pending: False,
        ),
    )
    time.sleep(0.05)
    master_thread = _thread_call(
        results,
        "master",
        lambda: checkpoint_sync.synchronize_checkpoint(
            {
                **_settings("master", coordination="tcp"),
                "checkpoint_id": "chk2",
            },
            defaults=defaults,
            launcher_params=_params(
                session_sync_role="master",
                session_sync_bind_host="127.0.0.1",
                session_sync_port=port,
            ),
            module_path="master_second_module",
            module_success=True,
            logger=LOGGER,
            continue_prompt=lambda _checkpoint, _pending: False,
        ),
    )
    master_thread.join(5)
    slave_thread.join(5)

    assert results["master"].checkpoint_success is True
    assert results["slave"].checkpoint_success is True
    assert results["master"].operator_continued is False
    assert results["slave"].operator_continued is False


def test_later_checkpoint_is_retryable_during_prior_release_phase():
    port = _reserve_port()
    expected = ["master", "early-slave", "later-slave"]
    defaults = {"timeout_seconds": 2, "retry_interval_seconds": 0.02}
    master_config = checkpoint_sync.CheckpointConfig.resolve(
        _settings(
            "master",
            coordination="tcp",
            checkpoint_id="chk1",
            expected_participants=expected,
        ),
        defaults=defaults,
        launcher_params=_params(
            session_sync_role="master",
            session_sync_bind_host="127.0.0.1",
            session_sync_port=port,
        ),
    )
    master_report = checkpoint_sync.CheckpointReport.create(
        master_config, module_path="master_first_module", module_success=True
    )
    early_config = checkpoint_sync.CheckpointConfig.resolve(
        _settings(
            "early-slave",
            coordination="tcp",
            checkpoint_id="chk1",
            expected_participants=expected,
        ),
        defaults=defaults,
        launcher_params=_params(
            session_sync_role="slave",
            session_sync_master_host="127.0.0.1",
            session_sync_port=port,
        ),
    )
    early_report = checkpoint_sync.CheckpointReport.create(
        early_config, module_path="early_first_module", module_success=True
    )
    later_config = checkpoint_sync.CheckpointConfig.resolve(
        _settings(
            "later-slave",
            coordination="tcp",
            checkpoint_id="chk2",
            expected_participants=expected,
        ),
        defaults=defaults,
        launcher_params=_params(
            session_sync_role="slave",
            session_sync_master_host="127.0.0.1",
            session_sync_port=port,
        ),
    )
    later_report = checkpoint_sync.CheckpointReport.create(
        later_config, module_path="later_second_module", module_success=True
    )
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(2)
    allow_override = threading.Event()
    results = {}
    progress = checkpoint_sync._WaitProgress(
        master_config, LOGGER, None, "master_second_module"
    )
    release_thread = _thread_call(
        results,
        "release",
        lambda: checkpoint_sync._complete_tcp_master(
            master_config,
            {"master": master_report, "early-slave": early_report},
            {},
            progress,
            LOGGER,
            server,
            time.monotonic() + 2,
            lambda _checkpoint, _pending: allow_override.is_set(),
            operator_continued=True,
            pending_participants=("later-slave",),
        ),
    )

    channel = JsonChannel(socket.create_connection(("127.0.0.1", port), timeout=1))
    channel.send({"type": "checkpoint_report", "report": later_report.to_dict()})
    response = channel.receive(1)
    channel.close()
    allow_override.set()
    release_thread.join(5)
    server.close()

    assert response == {"type": "checkpoint_unavailable", "checkpoint_id": "chk1"}
    assert not isinstance(results["release"], Exception)


def test_tcp_slave_can_reconnect_after_accepted_connection_drops():
    port = _reserve_port()
    results = {}
    defaults = {"timeout_seconds": 3, "retry_interval_seconds": 0.02}
    master_params = _params(
        session_sync_role="master",
        session_sync_bind_host="127.0.0.1",
        session_sync_port=port,
    )
    master_thread = _thread_call(
        results,
        "master",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings(
                "master",
                coordination="tcp",
                expected_participants=["master", "slave", "late"],
            ),
            defaults=defaults,
            launcher_params=master_params,
            module_path="archive",
            module_success=True,
            logger=LOGGER,
        ),
    )

    dropped_report = checkpoint_sync.CheckpointReport.create(
        checkpoint_sync.CheckpointConfig.resolve(
            _settings(
                "slave",
                coordination="tcp",
                expected_participants=["master", "slave", "late"],
            ),
            defaults=defaults,
            launcher_params=_params(
                session_sync_role="slave",
                session_sync_master_host="127.0.0.1",
                session_sync_port=port,
            ),
        ),
        module_path="archive",
        module_success=True,
    )
    deadline = time.monotonic() + 2
    while True:
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=0.1)
            break
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)
    dropped_channel = JsonChannel(sock)
    dropped_channel.send(
        {"type": "checkpoint_report", "report": dropped_report.to_dict()}
    )
    assert dropped_channel.receive(1)["type"] == "report_accepted"
    dropped_channel.close()

    slave_params = _params(
        session_sync_role="slave",
        session_sync_master_host="127.0.0.1",
        session_sync_port=port,
    )
    late_thread = _thread_call(
        results,
        "late",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings(
                "late",
                coordination="tcp",
                expected_participants=["master", "slave", "late"],
            ),
            defaults=defaults,
            launcher_params=slave_params,
            module_path="archive",
            module_success=True,
            logger=LOGGER,
        ),
    )
    time.sleep(0.1)
    slave_thread = _thread_call(
        results,
        "slave",
        lambda: checkpoint_sync.synchronize_checkpoint(
            _settings(
                "slave",
                coordination="tcp",
                expected_participants=["master", "slave", "late"],
            ),
            defaults=defaults,
            launcher_params=slave_params,
            module_path="archive",
            module_success=True,
            logger=LOGGER,
        ),
    )
    for thread in (master_thread, late_thread, slave_thread):
        thread.join(5)

    assert results["master"].checkpoint_success is True
    assert results["late"].checkpoint_success is True
    assert results["slave"].checkpoint_success is True
    assert results["master"].reports["slave"].status == "success"
