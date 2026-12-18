"""Tests for fatal error detection and timeout logic in BaseLauncher when using BonsaiLauncher."""

import time
import pytest
from unittest.mock import Mock

from openscope_experimental_launcher.launchers.bonsai_launcher import BonsaiLauncher

class DummyStream:
    def __init__(self, lines):
        self._lines = list(lines)
    def readline(self):
        if not self._lines:
            return b''
        # Return bytes to exercise decode path
        return (self._lines.pop(0) + "\n").encode('utf-8')
    def close(self):
        pass

class DummyProcess:
    def __init__(self, stderr_lines):
        self._poll = None
        self.stdout = DummyStream([])
        self.stderr = DummyStream(stderr_lines)
        self._terminated = False
        self.pid = 9999
        self.returncode = None
    def poll(self):
        return self.returncode
    def terminate(self):
        self._terminated = True
        self.returncode = 1
    def wait(self, timeout=None):
        # Immediately set returncode if terminated
        if self._terminated and self.returncode is None:
            self.returncode = 1
        return self.returncode

def test_timeout_terminates_process(monkeypatch):
    launcher = BonsaiLauncher()
    launcher.params.update({
        "subject_id": "mouse",
        "user_id": "tester",
        "output_root_folder": ".",
        "process_start_timeout_sec": 1,  # very short
        "fatal_error_patterns": []
    })
    # Process that never exits unless terminated
    class HangingProcess(DummyProcess):
        def __init__(self):
            super().__init__(stderr_lines=[])
        def wait(self, timeout=None):
            # Simulate hang by sleeping longer than timeout
            time.sleep(timeout or 0.1)
            return self.returncode
    proc = HangingProcess()
    launcher.process = proc
    # Run monitor which should timeout and terminate
    launcher._monitor_process()
    assert proc._terminated is True, "Process should be terminated after timeout"


def test_bonsai_retries_then_succeeds(monkeypatch):
    launcher = BonsaiLauncher()
    launcher.params.update({
        "subject_id": "mouse",
        "user_id": "tester",
        "output_root_folder": ".",
        "bonsai_max_retries": 2,
        "bonsai_retry_delay_sec": 0,
    })

    # Always agree to retry.
    monkeypatch.setattr("builtins.input", lambda *a, **k: "r")

    # Fail twice, then succeed.
    attempts = {"n": 0}

    class ImmediateExit(DummyProcess):
        def __init__(self, rc, stderr_lines=None):
            super().__init__(stderr_lines=stderr_lines or [])
            self.returncode = rc

    def fake_create_process():
        attempts["n"] += 1
        if attempts["n"] < 3:
            return ImmediateExit(1, stderr_lines=["hardware missing"])
        return ImmediateExit(0, stderr_lines=[])

    monkeypatch.setattr(launcher, "create_process", fake_create_process)

    assert launcher.start_experiment() is True
    assert attempts["n"] == 3


class ImmediateExitProcess(DummyProcess):
    def __init__(self, rc):
        super().__init__(stderr_lines=[])
        self.returncode = rc


def _make_launcher(extra_params=None):
    launcher = BonsaiLauncher()
    launcher.params.update({
        "subject_id": "mouse",
        "user_id": "tester",
        "output_root_folder": ".",
        "bonsai_retry_delay_sec": 0,
    })
    launcher.params.update(extra_params or {})
    return launcher


def _broken_input(*_a, **_k):
    raise OSError("stdin unavailable after Ctrl+C")


def test_interrupt_with_unreadable_prompt_aborts(monkeypatch):
    """Operator Ctrl+C + broken stdin must abort, never silently retry."""
    launcher = _make_launcher()
    attempts = {"n": 0}

    def fake_create_process():
        attempts["n"] += 1
        return ImmediateExitProcess(3221225786)

    monkeypatch.setattr(launcher, "create_process", fake_create_process)
    monkeypatch.setattr("builtins.input", _broken_input)
    launcher._sigint_received = True

    assert launcher.start_experiment() is False
    assert attempts["n"] == 1


def test_interrupt_prompt_defaults_to_abort_on_enter(monkeypatch):
    """Pressing Enter at the interrupt prompt takes the abort default."""
    launcher = _make_launcher()
    attempts = {"n": 0}

    def fake_create_process():
        attempts["n"] += 1
        return ImmediateExitProcess(3221225786)

    monkeypatch.setattr(launcher, "create_process", fake_create_process)
    monkeypatch.setattr("builtins.input", lambda *a, **k: "")
    launcher._sigint_received = True

    assert launcher.start_experiment() is False
    assert attempts["n"] == 1


def test_interrupt_answered_retry_still_retries(monkeypatch):
    """Retry remains available after an interrupt when explicitly chosen."""
    launcher = _make_launcher()
    attempts = {"n": 0}

    def fake_create_process():
        attempts["n"] += 1
        if attempts["n"] == 1:
            return ImmediateExitProcess(3221225786)
        return ImmediateExitProcess(0)

    monkeypatch.setattr(launcher, "create_process", fake_create_process)
    monkeypatch.setattr("builtins.input", lambda *a, **k: "r")
    launcher._sigint_received = True

    assert launcher.start_experiment() is True
    assert attempts["n"] == 2
    assert launcher._sigint_received is False


def test_second_ctrl_c_at_prompt_aborts(monkeypatch):
    """A Ctrl+C while the prompt is open means abort."""
    launcher = _make_launcher()
    attempts = {"n": 0}

    def fake_create_process():
        attempts["n"] += 1
        return ImmediateExitProcess(3221225786)

    def interrupted_input(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(launcher, "create_process", fake_create_process)
    monkeypatch.setattr("builtins.input", interrupted_input)
    launcher._sigint_received = True

    assert launcher.start_experiment() is False
    assert attempts["n"] == 1


def test_crash_with_unreadable_prompt_aborts_not_retries(monkeypatch):
    """A genuine crash with nobody at the prompt must not retry forever."""
    launcher = _make_launcher()
    attempts = {"n": 0}

    def fake_create_process():
        attempts["n"] += 1
        return ImmediateExitProcess(1)

    monkeypatch.setattr(launcher, "create_process", fake_create_process)
    monkeypatch.setattr("builtins.input", _broken_input)

    assert launcher.start_experiment() is False
    assert attempts["n"] == 1


def test_crash_unattended_retry_requires_explicit_opt_in(monkeypatch):
    """Packs can still opt into unattended retry via bonsai_failure_default."""
    launcher = _make_launcher({
        "bonsai_failure_default": "retry",
        "bonsai_max_retries": 1,
    })
    attempts = {"n": 0}

    def fake_create_process():
        attempts["n"] += 1
        return ImmediateExitProcess(1)

    monkeypatch.setattr(launcher, "create_process", fake_create_process)
    monkeypatch.setattr("builtins.input", _broken_input)

    assert launcher.start_experiment() is False
    assert attempts["n"] == 2  # initial attempt + the one opted-in retry
