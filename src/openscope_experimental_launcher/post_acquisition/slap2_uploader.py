"""Generate metadata and submit a SLAP2 session to the transfer service."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import shutil
import traceback
from typing import Any, Mapping

LOG = logging.getLogger(__name__)

_LAUNCHER_OWNED_UPLOAD_ARGS = {
    "session_path",
    "subject_id",
    "session_datetime",
    "upload_transfer_settings",
}
_PROD_TRANSFER_SERVICE_URL = "http://aind-data-transfer-service"
_DEV_TRANSFER_SERVICE_URL = "http://aind-data-transfer-service-dev"


def _read_json_object(path: Path, *, label: str) -> dict[str, Any]:
    """Read a required JSON object with an actionable error message."""
    if not path.is_file():
        raise FileNotFoundError(f"Missing {label}: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Invalid {label}: expected a JSON object in {path}")
    return value


def _resolve_upload_transfer_settings(
    value: Any, *, parameter_file_directory: str | None
) -> dict[str, Any] | None:
    """Return inline settings or load a JSON path relative to the parameter pack."""
    if value is None:
        return None
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str):
        raise TypeError(
            "upload_transfer_settings must be a JSON object or JSON file path"
        )
    settings_path = Path(value)
    if not settings_path.is_absolute():
        if not parameter_file_directory:
            raise ValueError(
                "a relative upload_transfer_settings path requires the original "
                "parameter-pack directory"
            )
        settings_path = Path(parameter_file_directory) / settings_path
    return _read_json_object(
        settings_path.resolve(), label="upload transfer settings"
    )


def _resolve_upload_script_args(
    value: Any, *, legacy_user_email: Any
) -> dict[str, Any]:
    """Validate keyword arguments forwarded to ``upload_session``."""
    if value is None:
        args: dict[str, Any] = {}
    elif isinstance(value, Mapping):
        args = dict(value)
    else:
        raise TypeError("upload_script_args must be a JSON object")

    conflicting = sorted(set(args) & _LAUNCHER_OWNED_UPLOAD_ARGS)
    if conflicting:
        raise ValueError(
            "upload_script_args cannot override launcher-owned argument(s): "
            + ", ".join(conflicting)
        )
    if legacy_user_email is not None:
        if "user_email" in args:
            raise ValueError(
                "user_email must be configured either at module level or in "
                "upload_script_args, not both"
            )
        args["user_email"] = legacy_user_email
    user_email = args.get("user_email")
    if user_email is not None and not isinstance(user_email, str):
        raise TypeError("user_email must be a string when provided")
    project = args.get("project")
    if project is not None and not isinstance(project, str):
        raise TypeError("project must be a string when provided")

    # Preserve the existing safe default while allowing an explicit override.
    args.setdefault("force", False)
    return args


def _redacted_upload_script_args(args: Mapping[str, Any]) -> dict[str, Any]:
    """Return upload arguments safe to include in the session log."""
    redacted = dict(args)
    if redacted.get("user_email") is not None:
        redacted["user_email"] = "<configured>"
    return redacted


def _upload_outcome_message(
    result: Any, upload_script_args: Mapping[str, Any]
) -> tuple[str, bool]:
    result_mapping = result if isinstance(result, Mapping) else {}
    if result_mapping.get("dry_run") is True or upload_script_args.get("dry_run") is True:
        return "SLAP2 upload dry run succeeded; no transfer job was submitted.", False
    if (
        result_mapping.get("validated_only") is True
        or upload_script_args.get("validate_request") is True
    ):
        return (
            "SLAP2 transfer request validation succeeded; no upload job was submitted.",
            False,
        )
    custom_url = upload_script_args.get("transfer_service_url")
    if custom_url:
        endpoint = str(custom_url)
    elif upload_script_args.get("test_upload") is True:
        endpoint = _DEV_TRANSFER_SERVICE_URL
    else:
        endpoint = _PROD_TRANSFER_SERVICE_URL
    return (
        "Transfer-service upload request accepted. Check upload status at "
        f"{endpoint.rstrip('/')}/jobs",
        True,
    )


def _write_event(handle, message: str) -> None:
    timestamp = datetime.now(timezone.utc).isoformat()
    print(f"[{timestamp}] {message}", file=handle, flush=True)


def _log_http_error(handle, exc: BaseException) -> None:
    response = getattr(exc, "response", None)
    if response is None:
        return
    _write_event(handle, f"HTTP status: {getattr(response, 'status_code', 'unknown')}")
    body = getattr(response, "text", None)
    if body:
        _write_event(handle, f"HTTP response body: {body}")


def _copy_root_instrument_if_needed(session_root: Path) -> None:
    """Promote the archived rig instrument file to the AIND session root."""
    destination = session_root / "instrument.json"
    source = session_root / "slap2" / "instrument.json"
    if not destination.exists() and source.is_file():
        shutil.copy2(source, destination)


def _confirm_transfer_service_upload(
    session_root: Path,
    *,
    confirm_before_upload: bool,
    assume_yes: bool,
) -> bool:
    if not confirm_before_upload or assume_yes:
        return True
    try:
        answer = input(
            f"Metadata JSONs are ready for {session_root}. "
            "Upload with aind-transfer-service? [y/N] "
        )
    except (EOFError, OSError):
        LOG.warning(
            "Upload confirmation is unavailable; transfer-service dispatch "
            "will not proceed"
        )
        return False
    return answer.strip().casefold() in {"y", "yes"}


def run_post_acquisition(
    params: Mapping[str, Any],
    overrides: Mapping[str, Any] | None = None,
) -> int:
    """Generate metadata and dispatch one transfer-service request.

    This module intentionally does not inspect acquisition state, archiver
    manifests, or synchronization results. Pipeline ordering and failure
    policies determine whether it is invoked. An explicit
    ``upload_script_args.project`` is forwarded as an in-memory project-name
    override during metadata generation and upload dispatch; this module never
    rewrites a source ``project.json``.
    """
    merged = dict(params)
    if overrides:
        merged.update(overrides)

    if merged.get("automatic_upload") is not True:
        LOG.info("Automatic SLAP2 upload is disabled; skipping upload")
        return 0

    session_value = (
        merged.get("upload_session_dir")
        or merged.get("session_dir")
        or merged.get("output_session_folder")
    )
    if not session_value:
        LOG.error(
            "Automatic upload requires upload_session_dir, session_dir, or "
            "output_session_folder"
        )
        return 2

    session_root = Path(str(session_value))
    if not session_root.is_dir():
        LOG.error("Upload session directory does not exist: %s", session_root)
        return 2

    try:
        upload_transfer_settings = _resolve_upload_transfer_settings(
            merged.get("upload_transfer_settings"),
            parameter_file_directory=merged.get("_parameter_file_directory"),
        )
        upload_script_args = _resolve_upload_script_args(
            merged.get("upload_script_args"),
            legacy_user_email=merged.get("user_email"),
        )
    except Exception as exc:  # noqa: BLE001 - configuration boundary
        LOG.error("Invalid SLAP2 upload configuration: %s", exc, exc_info=True)
        return 2

    upload_log = session_root / "launcher_metadata" / "upload.log"
    dispatch_accepted = False
    upload_operation_succeeded = False
    dispatch_result: Any = None
    outcome_message: str | None = None

    try:
        upload_log.parent.mkdir(parents=True, exist_ok=True)
        with upload_log.open("a", encoding="utf-8", buffering=1) as handle:
            _write_event(handle, "Automatic SLAP2 upload started")
            _write_event(handle, f"Archived session root: {session_root}")
            if upload_transfer_settings:
                _write_event(
                    handle,
                    "Upload transfer setting overrides: "
                    + json.dumps(
                        upload_transfer_settings, sort_keys=True, default=str
                    ),
                )
            _write_event(
                handle,
                "Upload script arguments: "
                + json.dumps(
                    _redacted_upload_script_args(upload_script_args),
                    sort_keys=True,
                    default=str,
                ),
            )

            with redirect_stdout(handle), redirect_stderr(handle):
                from slap2_onprem_handling.upload_slap2 import (
                    generate_metadata_jsons,
                    upload_session,
                    validate_raw_file_structure,
                )

                _write_event(handle, "Metadata generation started")
                _copy_root_instrument_if_needed(session_root)
                project_name_override = upload_script_args.get("project")
                generation_kwargs = (
                    {"project_name_override": project_name_override}
                    if project_name_override
                    else {}
                )
                subject_id, session_datetime = generate_metadata_jsons(
                    str(merged.get("session_uuid") or session_root.name),
                    session_root,
                    **generation_kwargs,
                )
                validate_raw_file_structure(session_root)
                _write_event(handle, "Metadata generation and local validation completed")

            if not _confirm_transfer_service_upload(
                session_root,
                confirm_before_upload=bool(
                    merged.get("confirm_before_upload", False)
                ),
                assume_yes=bool(merged.get("assume_yes", False)),
            ):
                _write_event(handle, "Transfer-service dispatch declined by operator")
                LOG.info(
                    "Transfer-service upload declined; generated metadata remains at %s",
                    session_root,
                )
                return 0

            with redirect_stdout(handle), redirect_stderr(handle):
                _write_event(handle, "Transfer-service dispatch started")
                upload_kwargs = dict(upload_script_args)
                if upload_transfer_settings is not None:
                    upload_kwargs["upload_transfer_settings"] = (
                        upload_transfer_settings
                    )
                result = upload_session(
                    session_root,
                    subject_id,
                    session_datetime,
                    **upload_kwargs,
                )
                dispatch_result = result
                outcome_message, dispatch_accepted = _upload_outcome_message(
                    result, upload_script_args
                )
                upload_operation_succeeded = True
                _write_event(
                    handle,
                    (
                        "Transfer-service dispatch accepted: "
                        if dispatch_accepted
                        else "Upload operation result: "
                    )
                    + json.dumps(result, sort_keys=True, default=str),
                )
                _write_event(handle, outcome_message)
        if outcome_message is not None:
            LOG.info(outcome_message)
        return 0
    except Exception as exc:  # noqa: BLE001 - preserve full post-acquisition record
        if upload_operation_succeeded:
            fallback_path = session_root / "upload_acceptance.json"
            try:
                fallback_path.write_text(
                    json.dumps(
                        {
                            "status": (
                                "accepted"
                                if dispatch_accepted
                                else "completed_without_submission"
                            ),
                            "recorded_at": datetime.now(timezone.utc).isoformat(),
                            "result": dispatch_result,
                            "upload_log_error": str(exc),
                        },
                        indent=2,
                        sort_keys=True,
                        default=str,
                    ),
                    encoding="utf-8",
                )
            except OSError:
                LOG.exception(
                    "Upload operation succeeded, but neither upload.log nor the "
                    "fallback result record could be updated"
                )
            LOG.warning(
                "Upload operation succeeded, but upload.log could "
                "not be updated: %s",
                exc,
            )
            if outcome_message is not None:
                LOG.info(outcome_message)
            return 0
        try:
            with upload_log.open("a", encoding="utf-8", buffering=1) as handle:
                _write_event(handle, f"Automatic SLAP2 upload failed: {exc}")
                _log_http_error(handle, exc)
                traceback.print_exc(file=handle)
        except OSError:
            LOG.exception("Automatic upload failed and upload.log could not be updated")
        LOG.error("Automatic SLAP2 upload failed; see %s", upload_log, exc_info=True)
        return 3
