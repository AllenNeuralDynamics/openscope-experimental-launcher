"""Generic cross-launcher synchronization checkpoints.

A checkpoint runs after a pipeline module. Each participant reports whether its
local module succeeded, then waits until every expected participant has
reported success or failure. Reports can be exchanged through a shared folder
or through a short-lived TCP master/slave handshake.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import time
from typing import Any, Callable, Mapping

from .session_sync import JsonChannel

DEFAULT_TIMEOUT_SECONDS = 24 * 60 * 60
DEFAULT_RETRY_INTERVAL_SECONDS = 60.0
DEFAULT_PARTNER_FAILURE = "fail"
_STATUS_VALUES = {"success", "failure"}
_POLICY_VALUES = {"fail", "continue"}


class CheckpointConfigurationError(ValueError):
    """Raised when checkpoint settings are inconsistent or incomplete."""


class CheckpointProtocolError(RuntimeError):
    """Raised when another participant sends an invalid checkpoint message."""


@dataclass(frozen=True)
class CheckpointConfig:
    """Resolved configuration for one module checkpoint."""

    coordination: str
    checkpoint_id: str
    participant_id: str
    expected_participants: tuple[str, ...]
    session_uuid: str
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    retry_interval_seconds: float = DEFAULT_RETRY_INTERVAL_SECONDS
    on_partner_failure: str = DEFAULT_PARTNER_FAILURE
    role: str | None = None
    bind_host: str = "0.0.0.0"
    master_host: str | None = None
    port: int | None = None
    prompt_to_continue: bool = False
    output_session_folder: str | None = None

    @property
    def uses_tcp(self) -> bool:
        return self.coordination.casefold() == "tcp"

    @classmethod
    def resolve(
        cls,
        settings: Mapping[str, Any],
        *,
        defaults: Mapping[str, Any] | None,
        launcher_params: Mapping[str, Any],
    ) -> "CheckpointConfig":
        """Resolve built-in, launcher-level, and module-level settings."""
        if not isinstance(settings, Mapping):
            raise CheckpointConfigurationError("synchronization must be an object")
        merged: dict[str, Any] = {
            "coordination": "tcp",
            "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
            "retry_interval_seconds": DEFAULT_RETRY_INTERVAL_SECONDS,
            "on_partner_failure": DEFAULT_PARTNER_FAILURE,
        }
        if defaults is not None:
            if not isinstance(defaults, Mapping):
                raise CheckpointConfigurationError(
                    "synchronization_defaults must be an object"
                )
            merged.update(defaults)
        merged.update(settings)

        coordination = _required_text(merged, "coordination")
        checkpoint_id = _safe_identifier(
            _required_text(merged, "checkpoint_id"), "checkpoint_id"
        )
        participant_id = _safe_identifier(
            str(
                merged.get("participant_id")
                or launcher_params.get("participant_id")
                or ""
            ).strip(),
            "participant_id",
        )
        session_uuid = _safe_identifier(
            str(launcher_params.get("session_uuid") or "").strip(), "session_uuid"
        )

        raw_expected = merged.get("expected_participants")
        if raw_expected is None:
            raw_expected = launcher_params.get("_synchronization_participants")
        if not isinstance(raw_expected, (list, tuple)) or not raw_expected:
            raise CheckpointConfigurationError(
                "expected_participants must be a nonempty list"
            )
        expected = tuple(
            _safe_identifier(str(value).strip(), "expected participant")
            for value in raw_expected
        )
        if len(set(expected)) != len(expected):
            raise CheckpointConfigurationError(
                "expected_participants must contain unique values"
            )
        if participant_id not in expected:
            raise CheckpointConfigurationError(
                f"participant_id {participant_id!r} is not in expected_participants"
            )

        timeout = _positive_number(merged, "timeout_seconds")
        retry_interval = _positive_number(merged, "retry_interval_seconds")
        on_partner_failure = str(merged.get("on_partner_failure", "fail")).lower()
        if on_partner_failure not in _POLICY_VALUES:
            raise CheckpointConfigurationError(
                "on_partner_failure must be 'fail' or 'continue'"
            )
        raw_validated_plan = launcher_params.get("_validated_synchronization_plan")
        if isinstance(raw_validated_plan, Mapping):
            raw_checkpoints = raw_validated_plan.get("checkpoints")
            if isinstance(raw_checkpoints, Mapping):
                approved = raw_checkpoints.get(checkpoint_id)
                if approved is None:
                    raise CheckpointConfigurationError(
                        f"checkpoint_id {checkpoint_id!r} was not approved at startup"
                    )
                if set(str(item) for item in approved) != set(expected):
                    raise CheckpointConfigurationError(
                        f"checkpoint_id {checkpoint_id!r} participants differ from "
                        "the startup-validated plan"
                    )

        role: str | None = None
        bind_host = "0.0.0.0"
        master_host: str | None = None
        port: int | None = None
        if coordination.casefold() == "tcp":
            role = str(
                merged.get("role")
                or launcher_params.get("session_sync_role")
                or launcher_params.get("session_sync_mode")
                or ""
            ).strip().lower()
            if role not in {"master", "slave"}:
                raise CheckpointConfigurationError(
                    "TCP synchronization requires role 'master' or 'slave'"
                )
            raw_port = (
                merged.get("port")
                or launcher_params.get("session_sync_checkpoint_port")
                or launcher_params.get("session_sync_port")
            )
            if raw_port is None:
                raise CheckpointConfigurationError(
                    "TCP synchronization requires a port"
                )
            try:
                port = int(raw_port)
            except (TypeError, ValueError) as exc:
                raise CheckpointConfigurationError(
                    "TCP synchronization port must be an integer"
                ) from exc
            if not 1 <= port <= 65535:
                raise CheckpointConfigurationError(
                    "TCP synchronization port must be between 1 and 65535"
                )
            bind_host = str(
                merged.get("bind_host")
                or launcher_params.get("session_sync_bind_host")
                or "0.0.0.0"
            )
            if role == "slave":
                master_host = str(
                    merged.get("master_host")
                    or launcher_params.get("session_sync_master_host")
                    or ""
                ).strip()
                if not master_host:
                    raise CheckpointConfigurationError(
                        "TCP slave synchronization requires master_host"
                    )

        prompt_to_continue = _boolean(
            merged,
            "prompt_to_continue",
            default=coordination.casefold() == "tcp",
        )

        return cls(
            coordination=coordination,
            checkpoint_id=checkpoint_id,
            participant_id=participant_id,
            expected_participants=expected,
            session_uuid=session_uuid,
            timeout_seconds=timeout,
            retry_interval_seconds=retry_interval,
            on_partner_failure=on_partner_failure,
            role=role,
            bind_host=bind_host,
            master_host=master_host,
            port=port,
            prompt_to_continue=prompt_to_continue,
            output_session_folder=(
                str(launcher_params["output_session_folder"])
                if launcher_params.get("output_session_folder")
                else None
            ),
        )


@dataclass(frozen=True)
class CheckpointReport:
    """One participant's terminal module result."""

    session_uuid: str
    checkpoint_id: str
    participant_id: str
    expected_participants: tuple[str, ...]
    module_path: str
    status: str
    completed_at: str
    machine: str
    error: str | None = None

    @classmethod
    def create(
        cls,
        config: CheckpointConfig,
        *,
        module_path: str,
        module_success: bool,
        error: str | None = None,
    ) -> "CheckpointReport":
        return cls(
            session_uuid=config.session_uuid,
            checkpoint_id=config.checkpoint_id,
            participant_id=config.participant_id,
            expected_participants=config.expected_participants,
            module_path=str(module_path),
            status="success" if module_success else "failure",
            completed_at=datetime.now(timezone.utc).isoformat(),
            machine=socket.gethostname(),
            error=error,
        )

    def to_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "session_uuid": self.session_uuid,
            "checkpoint_id": self.checkpoint_id,
            "participant_id": self.participant_id,
            "expected_participants": list(self.expected_participants),
            "module_path": self.module_path,
            "status": self.status,
            "completed_at": self.completed_at,
            "machine": self.machine,
        }
        if self.error:
            value["error"] = self.error
        return value

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CheckpointReport":
        expected = value.get("expected_participants")
        if not isinstance(expected, list):
            raise CheckpointProtocolError("Report expected_participants must be a list")
        status = str(value.get("status") or "")
        if status not in _STATUS_VALUES:
            raise CheckpointProtocolError("Report status must be success or failure")
        return cls(
            session_uuid=str(value.get("session_uuid") or ""),
            checkpoint_id=str(value.get("checkpoint_id") or ""),
            participant_id=str(value.get("participant_id") or ""),
            expected_participants=tuple(str(item) for item in expected),
            module_path=str(value.get("module_path") or ""),
            status=status,
            completed_at=str(value.get("completed_at") or ""),
            machine=str(value.get("machine") or ""),
            error=(str(value["error"]) if value.get("error") else None),
        )


@dataclass(frozen=True)
class CheckpointOutcome:
    """The complete result set observed by one launcher."""

    config: CheckpointConfig
    reports: Mapping[str, CheckpointReport]
    operator_continued: bool = False
    pending_participants: tuple[str, ...] = ()
    unacknowledged_releases: tuple[str, ...] = ()

    @property
    def partner_failures(self) -> tuple[str, ...]:
        return tuple(
            participant
            for participant in self.config.expected_participants
            if participant != self.config.participant_id
            and participant in self.reports
            and self.reports[participant].status == "failure"
        )

    @property
    def local_success(self) -> bool:
        return self.reports[self.config.participant_id].status == "success"

    @property
    def effective_success(self) -> bool:
        """Whether this launcher may proceed after applying its local policies."""
        if not self.local_success:
            return False
        return not self.partner_failures or self.config.on_partner_failure == "continue"

    @property
    def checkpoint_success(self) -> bool:
        """Backward-compatible alias for the local effective result."""
        return self.effective_success


@dataclass(frozen=True)
class _SynchronizationResult:
    reports: Mapping[str, CheckpointReport]
    operator_continued: bool = False
    pending_participants: tuple[str, ...] = ()
    unacknowledged_releases: tuple[str, ...] = ()


class _WaitProgress:
    """Render concise progress and detect an optional operator continuation."""

    def __init__(
        self,
        config: CheckpointConfig,
        logger: logging.Logger,
        continue_prompt: Callable[[str, tuple[str, ...]], bool] | None,
        next_step: str | None,
    ) -> None:
        self.config = config
        self.logger = logger
        self.continue_prompt = continue_prompt
        self.next_step = next_step
        self.started = time.monotonic()
        self.check_count = 0
        self._last_state: tuple[
            tuple[str, ...], tuple[str, ...], tuple[str, ...]
        ] | None = None
        self._next_heartbeat = self.started
        self._interactive = bool(getattr(sys.stdout, "isatty", lambda: False)())

    def update(
        self, reports: Mapping[str, CheckpointReport | str]
    ) -> tuple[bool, tuple[str, ...]]:
        self.check_count += 1
        checked_in = tuple(
            participant
            for participant in self.config.expected_participants
            if participant in reports
        )
        pending = tuple(
            participant
            for participant in self.config.expected_participants
            if participant not in reports
        )
        failures = tuple(
            participant
            for participant in self.config.expected_participants
            if participant in reports
            and _report_status(reports[participant]) == "failure"
        )
        now = time.monotonic()
        elapsed = _format_elapsed(now - self.started)
        state = (checked_in, pending, failures)
        message = (
            f"Waiting at sync checkpoint {self.config.checkpoint_id!r} | "
            f"reported {len(checked_in)}/{len(self.config.expected_participants)} | "
            f"checked in: {_names(checked_in)} | "
            f"failed: {_names(failures)} | pending: {_names(pending)} | "
            f"Status checks: {self.check_count} | {elapsed}"
        )
        if self._interactive and state != self._last_state:
            display_message = (
                f"Checkpoint {self.config.checkpoint_id!r} | "
                f"{len(checked_in)}/{len(self.config.expected_participants)} | "
                f"checked in: {_names(checked_in)} | failed: {_names(failures)} | "
                f"waiting: {_names(pending)}"
            )
            suffix = ""
            if pending and self.config.prompt_to_continue:
                if self.config.role == "slave":
                    destination = (
                        f" to {self.next_step!r}" if self.next_step else ""
                    )
                    suffix = (
                        "\nPress C to FORCE continue independently past "
                        f"synchronization checkpoint{destination}"
                    )
                elif self.next_step:
                    suffix = (
                        "\nPress C to FORCE continue past synchronization "
                        "checkpoint, abandon pending launchers, and continue "
                        f"to {self.next_step!r}"
                    )
                else:
                    suffix = (
                        "\nPress C to FORCE continue past synchronization "
                        "checkpoint and abandon pending launchers"
                    )
            print(display_message + suffix, flush=True)
        if state != self._last_state or now >= self._next_heartbeat:
            if self._interactive:
                self.logger.debug(message)
            else:
                self.logger.warning(message)
            self._last_state = state
            self._next_heartbeat = now + max(
                self.config.retry_interval_seconds, 300.0
            )

        if (
            pending
            and self.config.prompt_to_continue
            and self.continue_prompt is not None
            and self.continue_prompt(self.config.checkpoint_id, pending)
        ):
            self.finish_line()
            return True, pending
        return False, pending

    def finish_line(self) -> None:
        return


class _ReleaseWaitProgress:
    """Print durable state changes while waiting for release acknowledgements."""

    def __init__(
        self,
        config: CheckpointConfig,
        logger: logging.Logger,
        continue_prompt: Callable[[str, tuple[str, ...]], bool] | None,
        participants: tuple[str, ...],
        next_step: str | None,
    ) -> None:
        self.config = config
        self.logger = logger
        self.continue_prompt = continue_prompt
        self.participants = participants
        self.next_step = next_step
        self._last_state: tuple[tuple[str, ...], tuple[str, ...]] | None = None
        self._next_heartbeat = time.monotonic()
        self.interactive = bool(
            getattr(sys.stdout, "isatty", lambda: False)()
        )

    def update(
        self,
        awaiting_release: set[str],
        connected_participants: set[str],
    ) -> tuple[bool, tuple[str, ...]]:
        waiting = tuple(
            participant
            for participant in self.config.expected_participants
            if participant in awaiting_release
        )
        connected = tuple(
            participant
            for participant in self.config.expected_participants
            if participant in awaiting_release
            and participant in connected_participants
        )
        acknowledged = tuple(
            participant
            for participant in self.participants
            if participant not in awaiting_release
        )
        disconnected = tuple(
            participant
            for participant in waiting
            if participant not in connected_participants
        )
        state = (waiting, connected)
        message = (
            f"Checkpoint {self.config.checkpoint_id!r} waiting for release "
            "acknowledgements | "
            f"acknowledged: {_names(acknowledged)} | "
            f"connected: {_names(connected)} | waiting: {_names(waiting)} | "
            f"disconnected: {_names(disconnected)}"
        )
        if self.interactive and state != self._last_state:
            suffix = ""
            if waiting and self.config.prompt_to_continue:
                suffix = (
                    "\nPress C to FORCE continue past synchronization checkpoint "
                    "without pending release acknowledgements"
                )
                if self.next_step:
                    suffix += f" and continue to {self.next_step!r}"
            print(message + suffix, flush=True)
        now = time.monotonic()
        if state != self._last_state or now >= self._next_heartbeat:
            if self.interactive:
                self.logger.debug(message)
            else:
                self.logger.warning(message)
            self._last_state = state
            self._next_heartbeat = now + max(
                self.config.retry_interval_seconds, 300.0
            )
        continued = bool(
            waiting
            and self.config.prompt_to_continue
            and self.continue_prompt is not None
            and self.continue_prompt(self.config.checkpoint_id, waiting)
        )
        return continued, waiting


def _default_continue_prompt(
    checkpoint_id: str,
    pending: tuple[str, ...],
    next_step: str | None,
    role: str | None,
) -> bool:
    """Poll Windows console input and confirm a requested local continuation."""
    if not bool(getattr(sys.stdin, "isatty", lambda: False)()):
        return False
    try:
        import msvcrt
    except ImportError:
        return False
    if not msvcrt.kbhit():
        return False
    key = msvcrt.getwch().casefold()
    if key != "c":
        return False
    answer = input(
        _continue_confirmation_message(checkpoint_id, pending, next_step, role)
    )
    return answer.strip().casefold() == "y"


def _continue_confirmation_message(
    checkpoint_id: str,
    pending: tuple[str, ...],
    next_step: str | None,
    role: str | None = None,
) -> str:
    if role == "slave":
        return (
            f"\nCheckpoint {checkpoint_id!r} is still waiting for the master. "
            "Stop waiting and proceed past this checkpoint? This checkpoint "
            "will use only this launcher's local success status; other "
            "launchers' statuses are unknown. Normal synchronization will be "
            "attempted again at the next checkpoint. [y/N] "
        )
    destination = (
        f" and continue to {next_step!r}" if next_step else ""
    )
    if role == "master":
        names = ", ".join(pending)
        return (
            f"\nCheckpoint {checkpoint_id!r} is still waiting for {names}. "
            f"Abandon pending launchers ({names}){destination}? They will not "
            "receive a coordinated release and may remain blocked until they "
            "override this checkpoint or time out. Normal synchronization will "
            "be attempted again at the next checkpoint. [y/N] "
        )
    return (
        f"\nCheckpoint {checkpoint_id!r} is still waiting for "
        f"{', '.join(pending)}. Proceed without {', '.join(pending)}"
        f"{destination}? [y/N] "
    )


def _default_release_continue_prompt(
    checkpoint_id: str,
    participants: tuple[str, ...],
    next_step: str | None,
) -> bool:
    """Poll Windows console input for a release-acknowledgement override."""
    if not bool(getattr(sys.stdin, "isatty", lambda: False)()):
        return False
    try:
        import msvcrt
    except ImportError:
        return False
    if not msvcrt.kbhit():
        return False
    key = msvcrt.getwch().casefold()
    if key != "c":
        return False
    answer = input(
        _release_continue_confirmation_message(
            checkpoint_id, participants, next_step
        )
    )
    return answer.strip().casefold() == "y"


def _release_continue_confirmation_message(
    checkpoint_id: str,
    participants: tuple[str, ...],
    next_step: str | None,
) -> str:
    destination = f" and continue to {next_step!r}" if next_step else ""
    names = ", ".join(participants)
    return (
        f"\nCheckpoint {checkpoint_id!r} has not received release acknowledgement "
        f"from {names}. Proceed{destination}? {names} may remain blocked or time "
        "out. [y/N] "
    )


def _record_operator_continue(
    config: CheckpointConfig,
    pending: tuple[str, ...],
    progress: _WaitProgress,
    logger: logging.Logger,
) -> None:
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "session_uuid": config.session_uuid,
        "checkpoint_id": config.checkpoint_id,
        "participant_id": config.participant_id,
        "pending_participants": list(pending),
        "next_step": progress.next_step,
        "status_checks": progress.check_count,
        "elapsed_seconds": round(time.monotonic() - progress.started, 3),
        "coordination_role": config.role,
        "override_scope": "current_checkpoint",
    }
    if config.role == "slave":
        logger.warning(
            "Operator proceeded independently past checkpoint %s using only "
            "the local success status; other launcher statuses are unknown",
            config.checkpoint_id,
        )
    else:
        logger.warning(
            "Operator abandoned pending launchers at checkpoint %s: %s",
            config.checkpoint_id,
            _names(pending),
        )
    if not config.output_session_folder:
        return
    audit_path = (
        Path(config.output_session_folder)
        / "launcher_metadata"
        / "synchronization_overrides.jsonl"
    )
    try:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with audit_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, separators=(",", ":")) + "\n")
    except OSError as exc:
        logger.error("Could not write synchronization override audit: %s", exc)


def _record_release_override(
    config: CheckpointConfig,
    participants: tuple[str, ...],
    progress: _WaitProgress,
    logger: logging.Logger,
) -> None:
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "override_type": "release_acknowledgement",
        "session_uuid": config.session_uuid,
        "checkpoint_id": config.checkpoint_id,
        "participant_id": config.participant_id,
        "unacknowledged_releases": list(participants),
        "next_step": progress.next_step,
        "status_checks": progress.check_count,
        "elapsed_seconds": round(time.monotonic() - progress.started, 3),
    }
    logger.warning(
        "Operator continued past checkpoint %s without release acknowledgement "
        "from: %s",
        config.checkpoint_id,
        _names(participants),
    )
    if not config.output_session_folder:
        return
    audit_path = (
        Path(config.output_session_folder)
        / "launcher_metadata"
        / "synchronization_overrides.jsonl"
    )
    try:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with audit_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, separators=(",", ":")) + "\n")
    except OSError as exc:
        logger.error("Could not write synchronization override audit: %s", exc)


def _format_elapsed(seconds: float) -> str:
    total = max(int(seconds), 0)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _names(values: tuple[str, ...]) -> str:
    return ", ".join(values) if values else "none"


def _report_status(report: CheckpointReport | str) -> str:
    return report.status if isinstance(report, CheckpointReport) else str(report)


def _render_status_line(message: str, previous: str = "") -> str:
    width = max(shutil.get_terminal_size(fallback=(120, 24)).columns - 1, 20)
    rendered = message if len(message) <= width else message[: max(width - 3, 1)] + "..."
    padding = " " * max(len(previous) - len(rendered), 0)
    print("\r" + rendered + padding, end="", flush=True)
    return rendered


def _clear_status_line(previous: str) -> None:
    if previous:
        print("\r" + (" " * len(previous)) + "\r", end="", flush=True)


def synchronize_checkpoint(
    settings: Mapping[str, Any],
    *,
    defaults: Mapping[str, Any] | None,
    launcher_params: Mapping[str, Any],
    module_path: str,
    module_success: bool,
    logger: logging.Logger,
    next_step: str | None = None,
    continue_prompt: Callable[[str, tuple[str, ...]], bool] | None = None,
    checkpoint_server: socket.socket | None = None,
) -> CheckpointOutcome:
    """Publish a module result and wait for every checkpoint participant."""
    config = CheckpointConfig.resolve(
        settings, defaults=defaults, launcher_params=launcher_params
    )
    report = CheckpointReport.create(
        config, module_path=module_path, module_success=module_success
    )
    logger.info(
        "Prepared checkpoint %s report for %s (%s)",
        config.checkpoint_id,
        config.participant_id,
        report.status,
    )
    prompt = continue_prompt or (
        lambda checkpoint_id, pending: _default_continue_prompt(
            checkpoint_id, pending, next_step, config.role
        )
    )
    release_prompt = continue_prompt or (
        lambda checkpoint_id, participants: _default_release_continue_prompt(
            checkpoint_id, participants, next_step
        )
    )
    if config.uses_tcp:
        result = _synchronize_tcp(
            config,
            report,
            logger,
            prompt,
            release_prompt,
            next_step,
            checkpoint_server,
        )
    else:
        result = _synchronize_filesystem(
            config,
            report,
            logger,
            continue_prompt=prompt,
            next_step=next_step,
        )
    outcome = CheckpointOutcome(
        config=config,
        reports=result.reports,
        operator_continued=result.operator_continued,
        pending_participants=result.pending_participants,
        unacknowledged_releases=result.unacknowledged_releases,
    )
    if outcome.operator_continued:
        logger.warning(
            "Checkpoint %s is incomplete by operator override; missing: %s",
            config.checkpoint_id,
            _names(outcome.pending_participants),
        )
    if outcome.unacknowledged_releases:
        logger.warning(
            "Checkpoint %s completed by operator override without release "
            "acknowledgement from: %s",
            config.checkpoint_id,
            _names(outcome.unacknowledged_releases),
        )
    if outcome.partner_failures:
        log = logger.error if config.on_partner_failure == "fail" else logger.warning
        log(
            "Checkpoint %s partner failure(s): %s; policy=%s",
            config.checkpoint_id,
            ", ".join(outcome.partner_failures),
            config.on_partner_failure,
        )
    elif not outcome.operator_continued and not outcome.unacknowledged_releases:
        logger.info("Checkpoint %s completed", config.checkpoint_id)
    return outcome


def _synchronize_filesystem(
    config: CheckpointConfig,
    report: CheckpointReport,
    logger: logging.Logger,
    *,
    continue_prompt: Callable[[str, tuple[str, ...]], bool] | None = None,
    next_step: str | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> _SynchronizationResult:
    root = Path(config.coordination).expanduser()
    checkpoint_dir = root / config.session_uuid / config.checkpoint_id
    _write_json_atomic(checkpoint_dir / f"{config.participant_id}.json", report.to_dict())

    deadline = monotonic() + config.timeout_seconds
    progress = _WaitProgress(config, logger, continue_prompt, next_step)
    while True:
        reports: dict[str, CheckpointReport] = {}
        missing: list[str] = []
        for participant in config.expected_participants:
            path = checkpoint_dir / f"{participant}.json"
            if not path.is_file():
                missing.append(participant)
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise CheckpointProtocolError("checkpoint report must be an object")
                candidate = CheckpointReport.from_mapping(raw)
                _validate_report(config, candidate, expected_participant=participant)
            except (OSError, UnicodeError, json.JSONDecodeError, CheckpointProtocolError) as exc:
                raise CheckpointProtocolError(
                    f"Invalid checkpoint report {path}: {exc}"
                ) from exc
            reports[participant] = candidate

        if not missing:
            progress.finish_line()
            return _SynchronizationResult(reports)
        continued, pending = progress.update(reports)
        if continued:
            _record_operator_continue(config, pending, progress, logger)
            return _SynchronizationResult(
                reports,
                operator_continued=True,
                pending_participants=pending,
            )
        now = monotonic()
        if now >= deadline:
            progress.finish_line()
            raise TimeoutError(
                f"Checkpoint {config.checkpoint_id!r} timed out at {checkpoint_dir}; "
                f"missing participants: {', '.join(missing)}"
            )
        wait_seconds = min(config.retry_interval_seconds, max(deadline - now, 0))
        if config.prompt_to_continue:
            wait_deadline = monotonic() + wait_seconds
            while monotonic() < wait_deadline:
                continued, pending = progress.update(reports)
                if continued:
                    _record_operator_continue(config, pending, progress, logger)
                    return _SynchronizationResult(
                        reports,
                        operator_continued=True,
                        pending_participants=pending,
                    )
                sleep(min(0.25, max(wait_deadline - monotonic(), 0)))
        else:
            sleep(wait_seconds)


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        delete=False,
        dir=path.parent,
        prefix=f".{path.stem}.",
        suffix=".tmp",
        encoding="utf-8",
    ) as handle:
        json.dump(payload, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
        temporary = Path(handle.name)
    try:
        for attempt in range(3):
            try:
                temporary.replace(path)
                return
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.2 * (attempt + 1))
    finally:
        temporary.unlink(missing_ok=True)


def _synchronize_tcp(
    config: CheckpointConfig,
    report: CheckpointReport,
    logger: logging.Logger,
    continue_prompt: Callable[[str, tuple[str, ...]], bool] | None,
    release_continue_prompt: Callable[[str, tuple[str, ...]], bool] | None,
    next_step: str | None,
    checkpoint_server: socket.socket | None,
) -> _SynchronizationResult:
    if config.role == "master":
        return _tcp_master(
            config,
            report,
            logger,
            continue_prompt,
            release_continue_prompt,
            next_step,
            checkpoint_server,
        )
    return _tcp_slave(config, report, logger, continue_prompt, next_step)


def _tcp_master(
    config: CheckpointConfig,
    report: CheckpointReport,
    logger: logging.Logger,
    continue_prompt: Callable[[str, tuple[str, ...]], bool] | None,
    release_continue_prompt: Callable[[str, tuple[str, ...]], bool] | None,
    next_step: str | None,
    checkpoint_server: socket.socket | None,
) -> _SynchronizationResult:
    assert config.port is not None
    results = {config.participant_id: report}
    channels: dict[str, JsonChannel] = {}
    owns_server = checkpoint_server is None
    server = checkpoint_server or socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if owns_server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        if owns_server:
            server.bind((config.bind_host, config.port))
        elif server.getsockname()[1] != config.port:
            raise CheckpointConfigurationError(
                "Reserved checkpoint socket port does not match checkpoint configuration"
            )
        server.listen(max(len(config.expected_participants) - 1, 1))
        deadline = time.monotonic() + config.timeout_seconds
        progress = _WaitProgress(config, logger, continue_prompt, next_step)
        while True:
            if len(results) == len(config.expected_participants):
                break
            continued, pending = progress.update(results)
            if continued:
                _record_operator_continue(config, pending, progress, logger)
                return _complete_tcp_master(
                    config,
                    results,
                    channels,
                    progress,
                    logger,
                    server,
                    deadline,
                    release_continue_prompt,
                    operator_continued=True,
                    pending_participants=pending,
                )
            _send_progress(channels, config, results, progress.check_count, logger)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                progress.finish_line()
                missing = [p for p in config.expected_participants if p not in results]
                raise TimeoutError(
                    f"Checkpoint {config.checkpoint_id!r} timed out waiting for: "
                    + ", ".join(missing)
                )
            accept_interval = min(remaining, config.retry_interval_seconds)
            if config.prompt_to_continue:
                accept_interval = min(accept_interval, 0.25)
            server.settimeout(accept_interval)
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            channel = JsonChannel(conn)
            try:
                payload = channel.receive(
                    min(max(deadline - time.monotonic(), 0.001), 10.0)
                )
                if payload.get("type") != "checkpoint_report":
                    raise CheckpointProtocolError("Expected checkpoint_report")
                candidate = CheckpointReport.from_mapping(payload.get("report") or {})
                if (
                    candidate.session_uuid == config.session_uuid
                    and candidate.checkpoint_id != config.checkpoint_id
                ):
                    channel.send(
                        {
                            "type": "checkpoint_unavailable",
                            "checkpoint_id": config.checkpoint_id,
                        }
                    )
                    channel.close()
                    continue
                _validate_report(
                    config, candidate, expected_participant=candidate.participant_id
                )
                if candidate.participant_id == config.participant_id:
                    raise CheckpointProtocolError("Master participant cannot connect as slave")
                if candidate.participant_id in channels:
                    channels[candidate.participant_id].close()
                results[candidate.participant_id] = candidate
                channels[candidate.participant_id] = channel
                channel.send({"type": "report_accepted"})
                logger.info(
                    "Checkpoint %s accepted %s report from %s",
                    config.checkpoint_id,
                    candidate.status,
                    candidate.participant_id,
                )
            except Exception as exc:
                try:
                    channel.send({"type": "error", "reason": str(exc)})
                finally:
                    channel.close()
                if isinstance(exc, CheckpointProtocolError):
                    logger.warning("Rejected checkpoint connection: %s", exc)
                continue

        return _complete_tcp_master(
            config,
            results,
            channels,
            progress,
            logger,
            server,
            deadline,
            release_continue_prompt,
        )
    finally:
        for channel in channels.values():
            channel.close()
        if owns_server:
            server.close()


def _complete_tcp_master(
    config: CheckpointConfig,
    results: Mapping[str, CheckpointReport],
    channels: dict[str, JsonChannel],
    progress: _WaitProgress,
    logger: logging.Logger,
    server: socket.socket,
    deadline: float,
    release_continue_prompt: Callable[[str, tuple[str, ...]], bool] | None,
    *,
    operator_continued: bool = False,
    pending_participants: tuple[str, ...] = (),
) -> _SynchronizationResult:
    progress.finish_line()
    complete: dict[str, Any] = {
        "type": "checkpoint_complete",
        "reports": {
            participant: results[participant].to_dict()
            for participant in config.expected_participants
            if participant in results
        },
        "operator_continued": operator_continued,
        "pending_participants": list(pending_participants),
    }
    awaiting_release = {
        participant
        for participant in results
        if participant != config.participant_id
    }
    release_participants = tuple(
        participant
        for participant in config.expected_participants
        if participant in awaiting_release
    )
    release_progress = _ReleaseWaitProgress(
        config,
        logger,
        release_continue_prompt,
        release_participants,
        progress.next_step,
    )
    release_deadline = max(
        deadline,
        time.monotonic() + max(min(config.retry_interval_seconds, 10.0), 1.0),
    )
    retry_count = 1
    retry_at = min(
        time.monotonic() + config.retry_interval_seconds,
        release_deadline,
    )
    retry_message = ""
    while awaiting_release:
        _clear_status_line(retry_message)
        retry_message = ""
        continued, waiting = release_progress.update(
            awaiting_release, set(channels)
        )
        if continued:
            _record_release_override(config, waiting, progress, logger)
            return _SynchronizationResult(
                results,
                operator_continued=operator_continued,
                pending_participants=pending_participants,
                unacknowledged_releases=waiting,
            )
        for participant in tuple(awaiting_release):
            channel = channels.get(participant)
            if channel is None:
                continue
            try:
                channel.send(complete)
                acknowledgement = channel.receive(
                    _response_timeout(config, deadline=release_deadline)
                )
                if acknowledgement.get("type") != "checkpoint_ack":
                    raise CheckpointProtocolError(
                        f"Participant {participant!r} did not acknowledge checkpoint"
                    )
                channel.send({"type": "checkpoint_release"})
                release_acknowledgement = channel.receive(
                    _response_timeout(config, deadline=release_deadline)
                )
                if release_acknowledgement.get("type") != "checkpoint_release_ack":
                    raise CheckpointProtocolError(
                        f"Participant {participant!r} did not acknowledge release"
                    )
                awaiting_release.remove(participant)
                channel.close()
                channels.pop(participant, None)
            except (OSError, TimeoutError, CheckpointProtocolError) as exc:
                logger.warning(
                    "Checkpoint %s lost %s before release acknowledgement; "
                    "waiting for reconnect: %s",
                    config.checkpoint_id,
                    participant,
                    exc,
                )
                channel.close()
                channels.pop(participant, None)

        continued, waiting = release_progress.update(
            awaiting_release, set(channels)
        )
        if not awaiting_release:
            break
        if continued:
            _record_release_override(config, waiting, progress, logger)
            return _SynchronizationResult(
                results,
                operator_continued=operator_continued,
                pending_participants=pending_participants,
                unacknowledged_releases=waiting,
            )
        remaining = release_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Checkpoint {config.checkpoint_id!r} timed out waiting for release "
                "acknowledgement from: " + ", ".join(sorted(awaiting_release))
            )
        now = time.monotonic()
        if now >= retry_at:
            retry_count += 1
            retry_at = min(
                now + config.retry_interval_seconds,
                release_deadline,
            )
        if release_progress.interactive:
            seconds = max(1, math.ceil(retry_at - now))
            retry_message = _render_status_line(
                f"Checkpoint {config.checkpoint_id!r} release | "
                f"retry {retry_count} | retrying in {seconds}s",
                retry_message,
            )
        accept_interval = min(remaining, config.retry_interval_seconds)
        if config.prompt_to_continue:
            accept_interval = min(accept_interval, 0.25)
        server.settimeout(accept_interval)
        try:
            conn, _ = server.accept()
        except socket.timeout:
            continue
        _clear_status_line(retry_message)
        retry_message = ""
        channel = JsonChannel(conn)
        try:
            payload = channel.receive(
                min(max(release_deadline - time.monotonic(), 0.001), 10.0)
            )
            if payload.get("type") != "checkpoint_report":
                raise CheckpointProtocolError("Expected checkpoint_report")
            candidate = CheckpointReport.from_mapping(payload.get("report") or {})
            if (
                candidate.session_uuid == config.session_uuid
                and candidate.checkpoint_id != config.checkpoint_id
            ):
                channel.send(
                    {
                        "type": "checkpoint_unavailable",
                        "checkpoint_id": config.checkpoint_id,
                    }
                )
                channel.close()
                continue
            _validate_report(
                config, candidate, expected_participant=candidate.participant_id
            )
            if candidate.participant_id not in awaiting_release:
                raise CheckpointProtocolError(
                    "Participant is not awaiting checkpoint release"
                )
            accepted = results[candidate.participant_id]
            if (
                candidate.status != accepted.status
                or candidate.module_path != accepted.module_path
            ):
                raise CheckpointProtocolError(
                    "Reconnected report conflicts with the accepted report"
                )
            channels[candidate.participant_id] = channel
            channel.send({"type": "report_accepted"})
            logger.info(
                "Checkpoint %s reaccepted %s report from %s for release",
                config.checkpoint_id,
                candidate.status,
                candidate.participant_id,
            )
        except Exception as exc:
            try:
                channel.send({"type": "error", "reason": str(exc)})
            finally:
                channel.close()
    _clear_status_line(retry_message)
    return _SynchronizationResult(
        results,
        operator_continued=operator_continued,
        pending_participants=pending_participants,
    )


def _tcp_slave(
    config: CheckpointConfig,
    report: CheckpointReport,
    logger: logging.Logger,
    continue_prompt: Callable[[str, tuple[str, ...]], bool] | None,
    next_step: str | None,
) -> _SynchronizationResult:
    assert config.master_host is not None
    assert config.port is not None
    deadline = time.monotonic() + config.timeout_seconds
    last_error: Exception | None = None
    progress = _WaitProgress(config, logger, continue_prompt, next_step)
    observed_reports: dict[str, CheckpointReport | str] = {
        config.participant_id: report
    }
    retry_count = 0
    next_connection_log = time.monotonic()
    logger.info(
        "Submitting checkpoint %s %s report to TCP master %s:%s",
        config.checkpoint_id,
        report.status,
        config.master_host,
        config.port,
    )
    while time.monotonic() < deadline:
        continued, pending = progress.update(observed_reports)
        if continued:
            _record_operator_continue(config, pending, progress, logger)
            return _SynchronizationResult(
                {config.participant_id: report},
                operator_continued=True,
                pending_participants=pending,
            )
        channel: JsonChannel | None = None
        delivery_phase = "connecting"
        try:
            remaining = deadline - time.monotonic()
            sock = socket.create_connection(
                (config.master_host, config.port),
                timeout=min(
                    max(remaining, 0.001), config.retry_interval_seconds
                ),
            )
            channel = JsonChannel(sock)
            channel.send({"type": "checkpoint_report", "report": report.to_dict()})
            delivery_phase = "awaiting report acknowledgement"
            accepted = channel.receive(
                _response_timeout(config, deadline=deadline)
            )
            if accepted.get("type") == "checkpoint_unavailable":
                raise ConnectionError(
                    "master is currently serving checkpoint "
                    f"{accepted.get('checkpoint_id')!r}"
                )
                continue
            if accepted.get("type") == "error":
                raise CheckpointProtocolError(str(accepted.get("reason") or "rejected"))
            if accepted.get("type") != "report_accepted":
                raise CheckpointProtocolError("Master did not accept checkpoint report")
            logger.info(
                "Checkpoint %s %s report accepted by TCP master",
                config.checkpoint_id,
                report.status,
            )
            delivery_phase = "waiting for checkpoint completion"
            while True:
                continued, pending = progress.update(observed_reports)
                if continued:
                    _record_operator_continue(config, pending, progress, logger)
                    return _SynchronizationResult(
                        {config.participant_id: report},
                        operator_continued=True,
                        pending_participants=pending,
                    )
                receive_timeout = max(deadline - time.monotonic(), 0.001)
                if config.prompt_to_continue:
                    receive_timeout = min(receive_timeout, 0.25)
                try:
                    complete = channel.receive(receive_timeout)
                except socket.timeout:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Checkpoint wait timed out")
                    continue
                if complete.get("type") == "checkpoint_progress":
                    raw_statuses = complete.get("reports", {})
                    if not isinstance(raw_statuses, Mapping):
                        raise CheckpointProtocolError(
                            "Checkpoint progress reports must be an object"
                        )
                    observed_reports = {
                        str(participant): str(status)
                        for participant, status in raw_statuses.items()
                    }
                    progress.update(observed_reports)
                    continue
                break
            if complete.get("type") != "checkpoint_complete":
                raise CheckpointProtocolError("Master did not complete checkpoint")
            operator_continued = bool(complete.get("operator_continued", False))
            reports = _reports_from_payload(
                config,
                complete.get("reports"),
                allow_partial=operator_continued,
            )
            raw_pending = complete.get("pending_participants", [])
            if not isinstance(raw_pending, list):
                raise CheckpointProtocolError(
                    "Checkpoint pending_participants must be a list"
                )
            pending_participants = tuple(str(item) for item in raw_pending)
            expected_pending = tuple(
                participant
                for participant in config.expected_participants
                if participant not in reports
            )
            if pending_participants != expected_pending:
                raise CheckpointProtocolError(
                    "Checkpoint pending participant set does not match reports"
                )
            channel.send({"type": "checkpoint_ack"})
            delivery_phase = "waiting for checkpoint release"
            release = channel.receive(max(deadline - time.monotonic(), 0.001))
            if release.get("type") != "checkpoint_release":
                raise CheckpointProtocolError("Master did not release checkpoint")
            channel.send({"type": "checkpoint_release_ack"})
            progress.finish_line()
            return _SynchronizationResult(
                reports,
                operator_continued=operator_continued,
                pending_participants=pending_participants,
            )
        except CheckpointProtocolError:
            raise
        except (OSError, ConnectionError, TimeoutError) as exc:
            last_error = exc
            now = time.monotonic()
            if now >= next_connection_log:
                logger.info(
                    "Checkpoint %s report delivery pending while %s at %s:%s; retrying",
                    config.checkpoint_id,
                    delivery_phase,
                    config.master_host,
                    config.port,
                )
                next_connection_log = now + max(config.retry_interval_seconds, 30.0)
            logger.debug(
                "Checkpoint TCP failure while %s: %s: %s",
                delivery_phase,
                type(exc).__name__,
                exc,
            )
        finally:
            if channel is not None:
                channel.close()
        remaining = deadline - time.monotonic()
        if remaining > 0:
            retry_count += 1
            retry_pending: tuple[str, ...] = ()

            def _poll_continue() -> bool:
                nonlocal retry_pending
                continued, retry_pending = progress.update(observed_reports)
                return continued

            if _wait_for_tcp_retry(
                checkpoint_id=config.checkpoint_id,
                master_host=config.master_host,
                port=config.port,
                delay_seconds=min(config.retry_interval_seconds, remaining),
                deadline=deadline,
                retry_count=retry_count,
                continue_poll=_poll_continue,
            ):
                _record_operator_continue(config, retry_pending, progress, logger)
                return _SynchronizationResult(
                    {config.participant_id: report},
                    operator_continued=True,
                    pending_participants=retry_pending,
                )
    raise TimeoutError(
        f"Checkpoint {config.checkpoint_id!r} timed out connecting to TCP master "
        f"{config.master_host}:{config.port}: {last_error}"
    )


def _wait_for_tcp_retry(
    *,
    checkpoint_id: str,
    master_host: str,
    port: int,
    delay_seconds: float,
    deadline: float,
    retry_count: int = 1,
    continue_poll: Callable[[], bool] | None = None,
) -> bool:
    """Wait between connection attempts with a live interactive countdown."""
    if delay_seconds <= 0:
        return False
    interactive = bool(getattr(sys.stdout, "isatty", lambda: False)())
    retry_at = min(time.monotonic() + delay_seconds, deadline)
    last_message = ""
    while True:
        remaining = retry_at - time.monotonic()
        if remaining <= 0:
            break
        _clear_status_line(last_message)
        last_message = ""
        if continue_poll is not None and continue_poll():
            return True
        if interactive:
            seconds = max(1, math.ceil(remaining))
            message = (
                f"Checkpoint {checkpoint_id!r} | master unavailable | "
                f"retry {retry_count} | retrying in {seconds}s"
            )
            last_message = _render_status_line(message, last_message)
        time.sleep(min(1.0, remaining))
    _clear_status_line(last_message)
    return False


def _response_timeout(config: CheckpointConfig, *, deadline: float) -> float:
    remaining = max(deadline - time.monotonic(), 0.001)
    retry_window = max(min(config.retry_interval_seconds, 10.0), 0.1)
    return min(remaining, retry_window)


def _send_progress(
    channels: dict[str, JsonChannel],
    config: CheckpointConfig,
    reports: Mapping[str, CheckpointReport],
    check_count: int,
    logger: logging.Logger,
) -> None:
    _send_to_channels(
        channels,
        {
            "type": "checkpoint_progress",
            "checkpoint_id": config.checkpoint_id,
            "checked_in": [
                participant
                for participant in config.expected_participants
                if participant in reports
            ],
            "reports": {
                participant: reports[participant].status
                for participant in config.expected_participants
                if participant in reports
            },
            "pending": [
                participant
                for participant in config.expected_participants
                if participant not in reports
            ],
            "status_checks": check_count,
        },
        logger,
    )


def _send_to_channels(
    channels: dict[str, JsonChannel],
    payload: Mapping[str, Any],
    logger: logging.Logger,
) -> None:
    for participant, channel in tuple(channels.items()):
        try:
            channel.send(dict(payload))
        except OSError as exc:
            logger.warning(
                "Checkpoint channel to %s closed while sending %s: %s",
                participant,
                payload.get("type"),
                exc,
            )
            channel.close()
            channels.pop(participant, None)


def _reports_from_payload(
    config: CheckpointConfig,
    raw_reports: Any,
    *,
    allow_partial: bool = False,
) -> dict[str, CheckpointReport]:
    if not isinstance(raw_reports, Mapping):
        raise CheckpointProtocolError("Checkpoint result reports must be an object")
    report_participants = set(raw_reports)
    expected_participants = set(config.expected_participants)
    if (
        not report_participants.issubset(expected_participants)
        or (not allow_partial and report_participants != expected_participants)
    ):
        raise CheckpointProtocolError("Checkpoint result participant set does not match")
    reports: dict[str, CheckpointReport] = {}
    for participant in config.expected_participants:
        if participant not in raw_reports:
            continue
        raw = raw_reports[participant]
        if not isinstance(raw, Mapping):
            raise CheckpointProtocolError(
                f"Checkpoint report for {participant!r} must be an object"
            )
        report = CheckpointReport.from_mapping(raw)
        _validate_report(config, report, expected_participant=participant)
        reports[participant] = report
    return reports


def _validate_report(
    config: CheckpointConfig,
    report: CheckpointReport,
    *,
    expected_participant: str,
) -> None:
    if report.session_uuid != config.session_uuid:
        raise CheckpointProtocolError("session_uuid does not match")
    if report.checkpoint_id != config.checkpoint_id:
        raise CheckpointProtocolError("checkpoint_id does not match")
    if report.participant_id != expected_participant:
        raise CheckpointProtocolError("participant_id does not match")
    if report.participant_id not in config.expected_participants:
        raise CheckpointProtocolError("participant is not expected")
    if set(report.expected_participants) != set(config.expected_participants):
        raise CheckpointProtocolError("expected participant set does not match")
    if not report.module_path:
        raise CheckpointProtocolError("module_path is required")


def _required_text(values: Mapping[str, Any], key: str) -> str:
    value = str(values.get(key) or "").strip()
    if not value:
        raise CheckpointConfigurationError(f"{key} is required")
    return value


def _safe_identifier(value: str, label: str) -> str:
    if not value:
        raise CheckpointConfigurationError(f"{label} is required")
    if value in {".", ".."} or any(char in value for char in "\\/:*?\"<>|"):
        raise CheckpointConfigurationError(
            f"{label} must be a filesystem-safe identifier"
        )
    return value


def _positive_number(values: Mapping[str, Any], key: str) -> float:
    try:
        number = float(values[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckpointConfigurationError(f"{key} must be a number") from exc
    if number <= 0:
        raise CheckpointConfigurationError(f"{key} must be positive")
    return number


def _boolean(values: Mapping[str, Any], key: str, *, default: bool) -> bool:
    value = values.get(key, default)
    if isinstance(value, bool):
        return value
    raise CheckpointConfigurationError(f"{key} must be a boolean")
