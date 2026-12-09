import json
import logging
import socket
import threading
import time

import pytest

from openscope_experimental_launcher.launchers.base_launcher import BaseLauncher
from openscope_experimental_launcher.utils import session_sync as session_sync_utils
from openscope_experimental_launcher.utils import checkpoint_plan


def _reserve_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _run_in_thread(target, name, results):
    def runner():
        try:
            results[name] = target()
        except Exception as exc:  # pragma: no cover - captured for assertion
            results[name] = exc

    thread = threading.Thread(target=runner, name=name, daemon=True)
    thread.start()
    return thread


def test_session_sync_master_slave_handshake(tmp_path):
    port = _reserve_port()
    shared_session = "synced-session"

    master_params = {
        "session_sync_bind_host": "127.0.0.1",
        "session_sync_port": port,
        "session_sync_expected_slaves": 2,
        "session_sync_timeout_sec": 10,
        "session_sync_ack_timeout_sec": 5,
        "session_sync_session_name": shared_session,
        "session_sync_node_name": "master-node",
        "subject_id": "mouse",
    }

    results = {}
    master_thread = _run_in_thread(
        lambda: session_sync_utils.master_sync(
            dict(master_params), logging.getLogger(__name__), shared_session
        ),
        "session-sync-master",
        results,
    )

    time.sleep(0.2)

    slave_threads = []
    for slot in range(2):
        slave_params = {
            "session_sync_master_host": "127.0.0.1",
            "session_sync_port": port,
            "session_sync_timeout_sec": 10,
            "session_sync_ack_timeout_sec": 5,
            "session_sync_retry_delay_sec": 0.1,
            "session_sync_node_name": f"slave-{slot}",
            "subject_id": "mouse",
        }
        slave_threads.append(
            _run_in_thread(
                lambda p=slave_params: session_sync_utils.slave_sync(
                    p, logging.getLogger(__name__)
                ),
                f"session-sync-slave-{slot}",
                results,
            )
        )

    for thread in slave_threads:
        thread.join(timeout=10)
    master_thread.join(timeout=10)

    master_result = results["session-sync-master"]
    slave_results = [
        results["session-sync-slave-0"],
        results["session-sync-slave-1"],
    ]
    assert master_result.session_name == shared_session
    assert all(result.session_name == shared_session for result in slave_results)
    assert all(
        result.checkpoint_port == master_result.checkpoint_port
        for result in slave_results
    )
    assert master_result.checkpoint_server.getsockname()[1] == master_result.checkpoint_port
    master_result.checkpoint_server.close()


def test_session_sync_exchanges_and_stores_validated_checkpoint_plan():
    port = _reserve_port()
    shared_session = "checkpoint-session"
    common_pipeline = [
        {
            "module_path": "local_module_name_can_differ",
            "synchronization": {
                "checkpoint_id": "ready",
                "coordination": "tcp",
            },
        }
    ]
    master_params = {
        "participant_id": "behavior",
        "session_sync_role": "master",
        "session_sync_bind_host": "127.0.0.1",
        "session_sync_port": port,
        "session_sync_expected_slaves": 1,
        "session_sync_timeout_sec": 3,
        "session_sync_ack_timeout_sec": 3,
        "session_sync_session_name": shared_session,
        "subject_id": "mouse",
        "post_acquisition_pipeline": common_pipeline,
    }
    slave_params = {
        "participant_id": "ophys",
        "session_sync_role": "slave",
        "session_sync_master_host": "127.0.0.1",
        "session_sync_port": port,
        "session_sync_timeout_sec": 3,
        "session_sync_ack_timeout_sec": 3,
        "session_sync_retry_delay_sec": 0.01,
        "subject_id": "mouse",
        "post_acquisition_pipeline": [
            {
                "module_path": "different_module",
                "synchronization": {
                    "checkpoint_id": "ready",
                    "coordination": "tcp",
                },
            }
        ],
    }
    results = {}
    master_thread = _run_in_thread(
        lambda: session_sync_utils.master_sync(
            master_params, logging.getLogger(__name__), shared_session
        ),
        "master",
        results,
    )
    slave_thread = _run_in_thread(
        lambda: session_sync_utils.slave_sync(
            slave_params, logging.getLogger(__name__)
        ),
        "slave",
        results,
    )
    master_thread.join(5)
    slave_thread.join(5)

    master_result = results["master"]
    slave_result = results["slave"]
    assert master_result.session_name == shared_session
    assert slave_result.session_name == shared_session
    assert master_result.checkpoint_port == slave_result.checkpoint_port
    assert master_params["session_sync_checkpoint_port"] == master_result.checkpoint_port
    assert slave_params["session_sync_checkpoint_port"] == master_result.checkpoint_port
    assert master_params["_synchronization_participants"] == ["behavior", "ophys"]
    assert slave_params["_synchronization_participants"] == ["behavior", "ophys"]
    assert master_params["_validated_synchronization_plan"]["checkpoints"] == {
        "ready": ["behavior", "ophys"]
    }
    master_result.checkpoint_server.close()


def test_active_cohorts_reserve_distinct_checkpoint_ports():
    config = session_sync_utils.MasterConfig(
        bind_host="127.0.0.1",
        port=_reserve_port(),
        expected_slaves=1,
        timeout=1,
        ack_timeout=1,
        key_param="subject_id",
        explicit_key=None,
        name_param=None,
        explicit_name=None,
        node_name="master",
    )
    first_server, first_port = session_sync_utils._reserve_checkpoint_server(
        config, {}, logging.getLogger(__name__)
    )
    try:
        second_server, second_port = session_sync_utils._reserve_checkpoint_server(
            config, {}, logging.getLogger(__name__)
        )
        try:
            assert second_port != first_port
        finally:
            second_server.close()
    finally:
        first_server.close()


def test_session_sync_rejects_checkpoint_order_cycle():
    port = _reserve_port()
    base = {
        "session_sync_port": port,
        "session_sync_timeout_sec": 3,
        "session_sync_ack_timeout_sec": 3,
        "subject_id": "mouse",
        "synchronization_defaults": {"coordination": "shared"},
    }
    master_params = {
        **base,
        "participant_id": "a",
        "session_sync_role": "master",
        "session_sync_bind_host": "127.0.0.1",
        "session_sync_expected_slaves": 1,
        "post_acquisition_pipeline": [
            {"synchronization": {"checkpoint_id": "chk1"}},
            {"synchronization": {"checkpoint_id": "chk2"}},
        ],
    }
    slave_params = {
        **base,
        "participant_id": "b",
        "session_sync_role": "slave",
        "session_sync_master_host": "127.0.0.1",
        "session_sync_retry_delay_sec": 0.01,
        "post_acquisition_pipeline": [
            {"synchronization": {"checkpoint_id": "chk2"}},
            {"synchronization": {"checkpoint_id": "chk1"}},
        ],
    }
    results = {}
    master_thread = _run_in_thread(
        lambda: session_sync_utils.master_sync(master_params, logging.getLogger(__name__), "session"),
        "master",
        results,
    )
    slave_thread = _run_in_thread(
        lambda: session_sync_utils.slave_sync(slave_params, logging.getLogger(__name__)),
        "slave",
        results,
    )
    master_thread.join(5)
    slave_thread.join(5)

    assert "Checkpoint ordering cycle detected" in str(results["master"])
    assert isinstance(results["slave"], Exception)


def _write_rig_config(path, output_dir):
    content = f'rig_id = "rig-test"\noutput_root_folder = "{output_dir}"\n'
    path.write_text(content)


def _write_param_file(path, data):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)


def test_base_launcher_session_sync_master(monkeypatch, tmp_path):
    rig_cfg = tmp_path / "rig.toml"
    output_root = (tmp_path / "data").as_posix()
    _write_rig_config(rig_cfg, output_root)

    param_file = tmp_path / "params.json"
    _write_param_file(
        param_file,
        {
            "subject_id": "mouse",
            "user_id": "tester",
            "session_sync_role": "master",
            "session_sync_port": 41000,
            "session_sync_expected_slaves": 1,
        },
    )

    captured = {}

    def fake_master_sync(params, logger, default_name):
        captured["default"] = default_name
        return session_sync_utils.SessionSyncResult(
            session_name="shared-master",
            checkpoint_port=50002,
        )

    monkeypatch.setattr(session_sync_utils, "master_sync", fake_master_sync)

    launcher = BaseLauncher(param_file=str(param_file), rig_config_path=str(rig_cfg))
    launcher._maybe_synchronize_session_name()

    assert launcher.session_uuid == "shared-master"
    assert launcher.params["session_uuid"] == "shared-master"
    assert captured["default"]


def test_base_launcher_session_sync_slave(monkeypatch, tmp_path):
    rig_cfg = tmp_path / "rig.toml"
    output_root = (tmp_path / "data").as_posix()
    _write_rig_config(rig_cfg, output_root)

    param_file = tmp_path / "params.json"
    _write_param_file(
        param_file,
        {
            "subject_id": "mouse",
            "user_id": "tester",
            "session_sync_role": "slave",
            "session_sync_master_host": "localhost",
            "session_sync_port": 42000,
        },
    )

    monkeypatch.setattr(
        session_sync_utils,
        "slave_sync",
        lambda params, logger: session_sync_utils.SessionSyncResult(
            session_name="shared-slave",
            checkpoint_port=50002,
        ),
    )

    launcher = BaseLauncher(param_file=str(param_file), rig_config_path=str(rig_cfg))
    launcher._maybe_synchronize_session_name()

    assert launcher.session_uuid == "shared-slave"
    folder = launcher.determine_output_session_folder()
    assert folder.endswith("shared-slave")


def test_base_launcher_stop_releases_checkpoint_port(tmp_path):
    rig_cfg = tmp_path / "rig.toml"
    _write_rig_config(rig_cfg, (tmp_path / "data").as_posix())
    launcher = BaseLauncher(rig_config_path=str(rig_cfg))
    checkpoint_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    checkpoint_server.bind(("127.0.0.1", 0))
    checkpoint_port = checkpoint_server.getsockname()[1]
    launcher._checkpoint_server_socket = checkpoint_server

    launcher.stop()

    replacement = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        replacement.bind(("127.0.0.1", checkpoint_port))
    finally:
        replacement.close()


def test_checkpoint_pipeline_requires_startup_session_sync(tmp_path):
    rig_cfg = tmp_path / "rig.toml"
    _write_rig_config(rig_cfg, (tmp_path / "data").as_posix())
    param_file = tmp_path / "params.json"
    _write_param_file(
        param_file,
        {
            "subject_id": "mouse",
            "user_id": "tester",
            "participant_id": "behavior",
            "post_acquisition_pipeline": [
                {
                    "module_path": "archive",
                    "synchronization": {
                        "coordination": "shared",
                        "checkpoint_id": "ready",
                        "expected_participants": ["behavior", "ophys"],
                    },
                }
            ],
        },
    )
    launcher = BaseLauncher(param_file=str(param_file), rig_config_path=str(rig_cfg))

    with pytest.raises(checkpoint_plan.CheckpointPlanError, match="require session_sync_role"):
        launcher._maybe_synchronize_session_name()
