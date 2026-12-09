"""Tests for parameter-pack GUI helpers that do not require a display."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from openscope_experimental_launcher import params_gui


def test_load_param_pack(tmp_path):
    path = tmp_path / "pack.json"
    payload = {"launcher": "base", "subject_id": "123456"}
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert params_gui.load_param_pack(path) == payload


@pytest.mark.parametrize("payload", [[], {"subject_id": "123456"}])
def test_load_param_pack_rejects_invalid_payload(tmp_path, payload):
    path = tmp_path / "pack.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(params_gui.ParamPackError):
        params_gui.load_param_pack(path)


def test_start_launcher_processes_starts_all_without_waiting(
    tmp_path, monkeypatch
):
    script = tmp_path / "run_launcher.py"
    script.write_text("", encoding="utf-8")
    param_files = [tmp_path / "behavior.json", tmp_path / "imaging.json"]
    calls = []

    class FakeProcess:
        pass

    def fake_popen(command, **kwargs):
        calls.append((command, kwargs))
        return FakeProcess()

    monkeypatch.setattr(params_gui.subprocess, "Popen", fake_popen)

    processes = params_gui.start_launcher_processes(param_files, script)

    assert len(processes) == 2
    assert all(call[0][1:3] == ["/d", "/k"] for call in calls)
    assert [call[0][3] for call in calls] == [
        params_gui.subprocess.list2cmdline(
            [
                str(params_gui._console_python_executable()),
                str(script.resolve()),
                str(path.resolve()),
            ]
        )
        for path in param_files
    ]
    assert all(call[1]["cwd"] == str(tmp_path) for call in calls)
    assert [
        call[1]["env"][params_gui.CONSOLE_TITLE_ENV] for call in calls
    ] == [
        "OpenScope Experiment Launcher: behavior",
        "OpenScope Experiment Launcher: imaging",
    ]


def test_start_launcher_processes_titles_include_launcher_identity(
    tmp_path, monkeypatch
):
    script = tmp_path / "run_launcher.py"
    script.write_text("", encoding="utf-8")
    with_participant = tmp_path / "behavior.json"
    with_participant.write_text(
        json.dumps({"launcher": "bonsai", "participant_id": "behavior"}),
        encoding="utf-8",
    )
    without_participant = tmp_path / "imaging.json"
    without_participant.write_text(
        json.dumps({"launcher": "matlab"}), encoding="utf-8"
    )
    calls = []

    def fake_popen(command, **kwargs):
        calls.append((command, kwargs))
        return object()

    monkeypatch.setattr(params_gui.subprocess, "Popen", fake_popen)

    params_gui.start_launcher_processes(
        [with_participant, without_participant], script
    )

    assert [
        call[1]["env"][params_gui.CONSOLE_TITLE_ENV] for call in calls
    ] == [
        "OpenScope Experiment Launcher: behavior (behavior)",
        "OpenScope Experiment Launcher: imaging (matlab)",
    ]


def test_start_launcher_processes_forwards_identity(tmp_path, monkeypatch):
    script = tmp_path / "run_launcher.py"
    script.write_text("", encoding="utf-8")
    param_file = tmp_path / "behavior.json"
    calls = []

    def fake_popen(command, **kwargs):
        calls.append((command, kwargs))
        return object()

    monkeypatch.setattr(params_gui.subprocess, "Popen", fake_popen)

    params_gui.start_launcher_processes(
        [param_file],
        script,
        subject_id="123456",
        user_id="operator.name",
    )

    assert calls[0][0][3] == params_gui.subprocess.list2cmdline(
        [
            str(params_gui._console_python_executable()),
            str(script.resolve()),
            str(param_file.resolve()),
            "--subject_id",
            "123456",
            "--user_id",
            "operator.name",
        ]
    )


def test_console_python_replaces_pythonw(tmp_path, monkeypatch):
    pythonw = tmp_path / "pythonw.exe"
    python = tmp_path / "python.exe"
    pythonw.write_text("", encoding="utf-8")
    python.write_text("", encoding="utf-8")
    monkeypatch.setattr(params_gui.sys, "executable", str(pythonw))

    assert params_gui._console_python_executable() == python.resolve()


def test_prompt_for_identity_updates_gui_values(monkeypatch):
    app = params_gui.ParamsGuiApp.__new__(params_gui.ParamsGuiApp)
    app.root = Mock()
    app.subject_id = None
    app.user_id = None
    monkeypatch.setattr(
        params_gui,
        "prompt_for_identity",
        lambda *_args, **_kwargs: ("123456", "operator.name"),
    )

    app._prompt_for_identity()

    assert app.subject_id == "123456"
    assert app.user_id == "operator.name"


def test_cancel_identity_prompt_leaves_values_unset(monkeypatch):
    app = params_gui.ParamsGuiApp.__new__(params_gui.ParamsGuiApp)
    app.root = Mock()
    app.subject_id = None
    app.user_id = None
    monkeypatch.setattr(
        params_gui,
        "prompt_for_identity",
        lambda *_args, **_kwargs: None,
    )

    app._prompt_for_identity()

    assert app.subject_id is None
    assert app.user_id is None


def test_start_launchers_closes_gui_after_processes_stay_open(monkeypatch):
    app = params_gui.ParamsGuiApp.__new__(params_gui.ParamsGuiApp)
    app.root = Mock()
    behavior = Path("behavior.json")
    videos = Path("behavior-videos.json")
    app.param_files = [behavior, videos]
    app.processes = []
    app._opened_param_files = set()
    app._pending_processes = {}
    app.subject_id = "123456"
    app.user_id = "operator.name"
    app.start_button = Mock()
    app.status_label = Mock()
    callbacks = []
    app.root.after.side_effect = lambda _delay, callback: callbacks.append(
        callback
    )
    behavior_process = Mock(pid=1234)
    behavior_process.poll.return_value = None
    videos_process = Mock(pid=5678)
    videos_process.poll.return_value = 1
    videos_retry_process = Mock(pid=9012)
    videos_retry_process.poll.return_value = None
    processes = iter((behavior_process, videos_process, videos_retry_process))
    starts = []

    def start(param_files, **_kwargs):
        starts.extend(param_files)
        return [next(processes)]

    monkeypatch.setattr(params_gui, "start_launcher_processes", start)

    app._start_launchers()

    app.root.destroy.assert_not_called()
    callbacks.pop()()
    assert app._opened_param_files == {behavior}
    app.root.destroy.assert_not_called()
    app.status_label.configure.assert_called_with(
        text=(
            "Started 1 launcher: behavior\n"
            "Failed to start 1 launcher: behavior-videos"
        )
    )

    app._start_launchers()
    callbacks.pop()()

    assert starts == [behavior, videos, videos]
    app.root.destroy.assert_called_once_with()
