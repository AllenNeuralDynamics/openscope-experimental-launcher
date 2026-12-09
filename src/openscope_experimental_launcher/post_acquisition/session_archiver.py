"""Session archiver post-acquisition module.

This module copies files produced during a session to a network
location, verifies integrity, and then relocates the originals to a
backup/delete directory so they can be safely removed later. It keeps a
manifest to allow safe retries after interruptions.
"""
from __future__ import annotations

from copy import deepcopy
import json
import logging
import shutil
import tempfile
import time
from datetime import datetime, timezone
from fnmatch import fnmatch
from hashlib import new as new_hash
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Union
from uuid import uuid4

from openscope_experimental_launcher.utils import param_utils

LOG = logging.getLogger(__name__)

_MANIFEST_VERSION = 2
_RUN_MANIFEST_GLOB = "session_archiver_manifest_*.json"
_INCOMPLETE_STATUSES = {"in_progress", "failed"}
_DESTINATION_EMPTY = "empty"
_DESTINATION_UNIDENTIFIED = "unidentified"
_DESTINATION_DIFFERENT = "different_session"
_DESTINATION_SAME = "same_session"
_DEFAULT_MAX_RETRIES = 2
_RESOURCE_USAGE_REL_PATH = "launcher_metadata/resource_usage.json"
_LAUNCHER_LOG_REL_PATH = "launcher_metadata/launcher.log"


def _classify_destination(
    network_dir: Path,
    *,
    session_uuid: str | None,
    archive_id: str | None,
) -> str:
    if not network_dir.exists() or not any(path.is_file() for path in network_dir.rglob("*")):
        return _DESTINATION_EMPTY
    if session_uuid is None or archive_id is None:
        return _DESTINATION_UNIDENTIFIED
    metadata_dir = network_dir / "launcher_metadata"
    for manifest_path in sorted(metadata_dir.glob(_RUN_MANIFEST_GLOB), reverse=True):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(manifest, dict):
            continue
        if (
            str(manifest.get("session_uuid") or "") == str(session_uuid)
            and str(manifest.get("archive_id") or "") == str(archive_id)
        ):
            return _DESTINATION_SAME
        return _DESTINATION_DIFFERENT
    return _DESTINATION_UNIDENTIFIED


def _existing_destination_prompt(state: str) -> str:
    if state == _DESTINATION_SAME:
        description = (
            "The destination has files already archived from this session.\n"
            "Unchanged files will be verified and skipped. Missing or corrupt "
            "files will be repaired, and changed files will replace existing "
            "destination files. Existing data could be overwritten."
        )
    elif state == _DESTINATION_DIFFERENT:
        description = (
            "The destination appears to already have archived data from a different session.\n"
            "Existing data could be overwritten if we proceed."
        )
    else:
        description = (
            "The destination already has archived files.\n"
            "Existing data could be overwritten if we proceed."
        )
    return f"{description}\nAre you sure you want to proceed? y/N"


class DeferredTransfer(RuntimeError):
    """Raised when a file cannot complete transfer but should be retried later."""

    def __init__(self, rel_key: str, message: str) -> None:
        super().__init__(message)
        self.rel_key = rel_key
        self.message = message


class SessionArchiver:
    """Move session output to a network path with verification."""

    def __init__(
        self,
        session_dir: Path,
        network_dir: Path,
        backup_dir: Path,
        *,
        manifest_path: Path,
        routing_manifest_path: Path | None = None,
        checksum_algo: str = "sha256",
        include_patterns: Iterable[str] = ("*",),
        exclude_patterns: Iterable[str] = (),
        dry_run: bool = False,
        skip_completed: bool = True,
        max_retries: int = _DEFAULT_MAX_RETRIES,
        remove_empty_dirs: bool = False,
        enable_network_copy: bool = True,
        enable_backup_copy: bool = True,
        session_uuid: str | None = None,
        archive_id: str | None = None,
    ) -> None:
        self.session_dir = session_dir
        self.network_dir = network_dir
        self.backup_dir = backup_dir
        self.manifest_path = manifest_path
        self.routing_manifest_path = routing_manifest_path
        self.checksum_algo = checksum_algo
        self.include_patterns = self._normalize_patterns(include_patterns, default="*")
        self.exclude_patterns = self._normalize_patterns(exclude_patterns)
        self.dry_run = dry_run
        self.skip_completed = skip_completed
        self.max_retries = max(0, max_retries)
        self.remove_empty_dirs = remove_empty_dirs
        self.enable_network_copy = bool(enable_network_copy)
        self.enable_backup_copy = bool(enable_backup_copy)
        self.session_uuid = session_uuid
        self.archive_id = archive_id
        self.network_metadata_dir = self.network_dir / "launcher_metadata"
        self.network_run_manifest_path: Path | None = None
        self._network_manifest: Dict[str, Any] = {}
        self._resuming_local_journal = False
        completed_history, incomplete_runs = self._load_destination_run_manifests()
        if completed_history:
            history_path, history_manifest = completed_history
            self._network_manifest = history_manifest
            LOG.info(
                "Using latest completed destination manifest: %s",
                history_path,
            )

        local_manifest: Dict[str, Any] = {}
        if self.manifest_path.exists():
            try:
                local_manifest = self._read_manifest(self.manifest_path)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
                LOG.warning(
                    "Ignoring unreadable local archival journal %s: %s",
                    self.manifest_path,
                    exc,
                )
                local_manifest = {}

        self._manifest: Dict[str, Any] = {}
        if local_manifest:
            summary = local_manifest.get("archive_summary", {})
            status = summary.get("status") if isinstance(summary, dict) else None
            run_id = local_manifest.get("run_id")
            matching_run = incomplete_runs.get(str(run_id)) if run_id else None
            legacy_resume = not run_id and not self._network_manifest
            if (
                status in _INCOMPLETE_STATUSES
                and self._manifest_identity_matches(local_manifest)
                and (matching_run is not None or legacy_resume)
            ):
                self._manifest = local_manifest
                self._resuming_local_journal = True
                if matching_run is not None:
                    self.network_run_manifest_path = matching_run[0]
                LOG.info("Resuming incomplete local archival journal: %s", self.manifest_path)

        if not self._manifest and self._network_manifest:
            self._manifest = deepcopy(self._network_manifest)
            LOG.info(
                "Initialized working journal from timestamped destination history in: %s",
                self.network_metadata_dir,
            )
        elif not self._manifest and local_manifest:
            LOG.warning(
                "Ignoring local journal without matching incomplete destination run: %s",
                self.manifest_path,
            )
        if not self._manifest:
            self._manifest = self._new_manifest()
        self._manifest["manifest_version"] = _MANIFEST_VERSION
        if self.session_uuid is not None:
            self._manifest["session_uuid"] = self.session_uuid
        if self.archive_id is not None:
            self._manifest["archive_id"] = self.archive_id
        self.successful = 0
        self.verified = 0
        self.failed = 0
        self.deferred = 0
        self.network_complete = False

        self._routing_paths: list[Path] | None = None
        self._routing_rel: set[str] = set()
        if self.routing_manifest_path and self.routing_manifest_path.exists():
            try:
                data = json.loads(self.routing_manifest_path.read_text(encoding="utf-8"))
                entries = data.get("entries", [])
                paths: list[Path] = []
                for entry in entries:
                    for rel in entry.get("files", []) or []:
                        rel_path = Path(rel)
                        paths.append(self.session_dir / rel_path)
                        self._routing_rel.add(rel_path.as_posix())
                # Always include key session metadata even if omitted from routing manifest
                # (routing manifests typically list only acquisition outputs).
                always_include = [
                    "subject.json",
                    "project.json",
                    "instrument.json",
                    "slap2_machine.json",
                ]
                # Ensure launcher_metadata directory is transferred
                launcher_meta_dir = self.session_dir / "launcher_metadata"
                if launcher_meta_dir.exists():
                    for path in launcher_meta_dir.rglob("*"):
                        if path.is_file() and not self._is_manifest_path(path):
                            rel_path = path.relative_to(self.session_dir)
                            always_include.append(rel_path.as_posix())
                for required_rel in always_include:
                    rel_path = Path(required_rel)
                    full_path = self.session_dir / rel_path
                    if full_path.exists():
                        paths.append(full_path)
                        self._routing_rel.add(rel_path.as_posix())
                self._routing_paths = paths
                LOG.info("Routing manifest loaded (%d files): %s", len(paths), self.routing_manifest_path)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("Failed to load routing manifest %s: %s", self.routing_manifest_path, exc)

    def run(self) -> None:
        start_time = datetime.now(timezone.utc)
        if not self._resuming_local_journal or self.network_run_manifest_path is None:
            run_id = f"{start_time.strftime('%Y%m%dT%H%M%S%fZ')}_{uuid4().hex[:8]}"
            self._manifest["run_id"] = run_id
            self.network_run_manifest_path = (
                self.network_metadata_dir
                / f"session_archiver_manifest_{run_id}.json"
            )
        previous_summary = self._manifest.get("archive_summary", {})
        started_at = (
            previous_summary.get("started_at")
            if self._resuming_local_journal and isinstance(previous_summary, dict)
            else None
        )
        self._set_archive_summary(
            status="in_progress",
            started_at=started_at or start_time.isoformat(),
            completed_at=None,
            network_selected_files=0,
            network_verified_files=0,
            network_failed_files=0,
            pending_backup_files=0,
        )
        if self.enable_network_copy and not self.dry_run:
            self._write_manifest_atomic(self.network_run_manifest_path)
        bytes_transferred = 0
        # Always iterate full session for backup; gate network copy per routing manifest when present.
        all_files = list(self._iter_session_files())
        current_rel = {
            path.relative_to(self.session_dir).as_posix() for path in all_files
        }
        if self._routing_paths is None:
            network_expected = set(current_rel) if self.enable_network_copy else set()
        else:
            network_expected = set(self._routing_rel) if self.enable_network_copy else set()
        if self.enable_network_copy:
            network_expected.update(self._network_manifest_files())
            if self._resuming_local_journal:
                network_expected.update(self._manifest_network_files(self._manifest))

        missing_routed = sorted(network_expected - current_rel)
        for rel_key in missing_routed:
            if self.skip_completed and self._verify_completed_destination(rel_key):
                self.verified += 1
                LOG.info("Verified archived file '%s' from destination manifest", rel_key)
                continue
            backup_path = self.backup_dir / Path(rel_key)
            if backup_path.is_file():
                try:
                    bytes_transferred += self._repair_from_backup(rel_key, backup_path)
                    self.successful += 1
                    LOG.info("Repaired archived file '%s' from backup", rel_key)
                    continue
                except Exception as exc:  # noqa: BLE001
                    LOG.error(
                        "Failed to repair archived file '%s' from backup: %s",
                        rel_key,
                        exc,
                        exc_info=True,
                    )
            self.failed += 1
            expected_path = self.network_dir / Path(rel_key)
            self._mark_file(
                rel_key,
                status="error",
                network_copy=True,
                backup_copy=False,
                network_path=str(expected_path),
                error="Archived file is invalid and no local source is available",
            )
            LOG.error(
                "Archived file is invalid and no local source is available: %s",
                rel_key,
            )
        total_files = len(all_files)
        LOG.warning("Session archiver started | files=%d | network=%s | backup=%s", total_files, self.enable_network_copy, self.enable_backup_copy)
        iterator = iter(all_files)
        last_progress = datetime.now(timezone.utc)
        for file_path in iterator:
            rel_path = file_path.relative_to(self.session_dir)
            rel_key = rel_path.as_posix()

            network_allowed = (self._routing_paths is None) or (rel_key in self._routing_rel)
            if (
                self.skip_completed
                and network_allowed
                and self._verify_completed_destination(rel_key, source=file_path)
            ):
                self.verified += 1
                LOG.info("Verified previously archived file '%s'", rel_key)
                continue

            try:
                transferred = self._process_single_file(file_path, rel_path, network_allowed=network_allowed)
                bytes_transferred += transferred
                self.successful += 1
            except DeferredTransfer as exc:
                self.deferred += 1
                LOG.warning(
                    "Deferred cleanup for '%s': %s",
                    exc.rel_key,
                    exc.message,
                )
            except Exception as exc:  # noqa: BLE001
                self.failed += 1
                LOG.error("Failed to archive '%s': %s", rel_key, exc, exc_info=True)
                network_selected = self.enable_network_copy and network_allowed
                fields: Dict[str, Any] = {
                    "network_copy": network_selected,
                    "backup_copy": self.enable_backup_copy,
                    "error": str(exc),
                }
                if network_selected:
                    fields["network_path"] = str(self.network_dir / rel_path)
                self._mark_file(rel_key, status="error", **fields)

            now = datetime.now(timezone.utc)
            if (now - last_progress).total_seconds() >= 10:
                processed = self.successful + self.failed + self.deferred
                LOG.warning(
                    "Archiver progress: %d/%d files | success=%d deferred=%d failed=%d",
                    processed,
                    total_files,
                    self.successful,
                    self.deferred,
                    self.failed,
                )
                last_progress = now

        if self.remove_empty_dirs and not self.dry_run:
            self._prune_empty_directories()

        self._finalize_manifest(network_expected)

        elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
        self._log_transfer_summary(bytes_transferred, elapsed)
        LOG.warning(
            "Archiver finished: copied=%d verified=%d deferred=%d failed=%d | elapsed=%.1fs",
            self.successful,
            self.verified,
            self.deferred,
            self.failed,
            elapsed,
        )

    @staticmethod
    def _normalize_patterns(patterns: Iterable[str] | None, *, default: Optional[str] = None) -> list[str]:
        if patterns is None:
            return [default] if default else []
        if isinstance(patterns, str):
            return [patterns]
        normalized = [pat for pat in patterns if pat]
        if not normalized and default:
            normalized.append(default)
        return normalized

    def _iter_session_files(self) -> Iterable[Path]:
        paths = [
            path
            for path in self.session_dir.rglob("*")
            if (
                path.is_file()
                and not self._is_manifest_path(path)
                and self._should_transfer(path)
            )
        ]

        def archive_phase(path: Path) -> int:
            rel = path.relative_to(self.session_dir).as_posix()
            if rel == _LAUNCHER_LOG_REL_PATH:
                return 3
            if rel == _RESOURCE_USAGE_REL_PATH:
                return 2
            if rel.startswith("launcher_metadata/"):
                return 1
            return 0

        paths.sort(key=archive_phase)
        yield from paths

    def _is_manifest_path(self, path: Path) -> bool:
        """Return whether *path* is the live archiver manifest."""
        return path.resolve() == self.manifest_path.resolve()

    def _iter_routed_files(self) -> Iterable[Path]:
        # Follow routing manifest entries; fall back to full traversal if missing files
        assert self._routing_paths is not None
        yielded: set[Path] = set()
        for path in self._routing_paths:
            if path.exists() and path.is_file():
                yielded.add(path)
                yield path
        # Include any other files not captured by routing manifest
        for path in self._iter_session_files():
            if path not in yielded:
                yield path

    def _should_transfer(self, path: Path) -> bool:
        rel = path.relative_to(self.session_dir).as_posix()
        if any(fnmatch(rel, pattern) or fnmatch(path.name, pattern) for pattern in self.exclude_patterns):
            return False
        if not self.include_patterns:
            return True
        return any(fnmatch(rel, pattern) or fnmatch(path.name, pattern) for pattern in self.include_patterns)

    def _process_single_file(self, source: Path, rel_path: Path, *, network_allowed: bool = True) -> int:
        rel_key = rel_path.as_posix()
        dest_path = self.network_dir / rel_path if (self.enable_network_copy and network_allowed) else None
        backup_path = self.backup_dir / rel_path if self.enable_backup_copy else None

        LOG.info("Transferring '%s'", rel_key)

        if not (self.enable_network_copy and network_allowed) and not self.enable_backup_copy:
            LOG.info("Network and backup transfers disabled; skipping '%s'", rel_key)
            self._mark_file(
                rel_key,
                status="skipped",
                network_copy=False,
                backup_copy=False,
                reason="transfers_disabled",
            )
            return 0

        if self.dry_run:
            LOG.info("Dry run enabled; skipping copy and move for '%s'", rel_key)
            self._mark_file(
                rel_key,
                status="skipped",
                network_copy=self.enable_network_copy,
                backup_copy=self.enable_backup_copy,
            )
            return 0

        retries = 0
        file_size = source.stat().st_size if source.exists() else 0
        while True:
            try:
                entry_fields: Dict[str, Any] = {
                    "network_copy": self.enable_network_copy and network_allowed,
                    "backup_copy": self.enable_backup_copy,
                }

                if self.enable_network_copy and network_allowed:
                    if dest_path is None:
                        raise ValueError("Destination path unavailable for network copy")
                    self._copy_with_temp(source, dest_path)
                    checksum = self._verify_checksum(source, dest_path)
                    entry_fields["checksum"] = checksum
                    entry_fields["network_path"] = str(dest_path)
                elif self.enable_backup_copy:
                    entry_fields["checksum"] = self._compute_digest(source)
                else:
                    entry_fields["checksum"] = self._compute_digest(source)

                if self.enable_backup_copy:
                    if backup_path is None:
                        raise ValueError("Backup path unavailable for original relocation")
                    try:
                        self._copy_to_backup(source, backup_path)
                        entry_fields["backup_path"] = str(backup_path)
                    except PermissionError as exc:
                        if backup_path.exists():
                            backup_path.unlink(missing_ok=True)
                        entry_fields["backup_copy"] = False
                        entry_fields["backup_error"] = str(exc)
                        entry_fields["original_path"] = str(source)
                        self._mark_file(rel_key, status="pending_backup", **entry_fields)
                        raise DeferredTransfer(
                            rel_key,
                            f"source file locked during backup copy: {exc}",
                        ) from exc
                else:
                    LOG.info("Backup copy disabled; retaining original file '%s'", rel_key)

                self._mark_file(rel_key, status="complete", **entry_fields)
                break
            except DeferredTransfer:
                raise
            except Exception:  # noqa: BLE001
                retries += 1
                if retries > self.max_retries:
                    raise
                LOG.warning(
                    "Retrying transfer for '%s' (%s/%s)",
                    rel_key,
                    retries,
                    self.max_retries,
                    exc_info=True,
                )
        return file_size if self.enable_network_copy else 0

    def _log_transfer_summary(self, bytes_transferred: int, elapsed_seconds: float) -> None:
        if bytes_transferred <= 0:
            LOG.info("Transfer summary: no data transferred.")
            return
        if elapsed_seconds <= 0:
            LOG.info(
                "Transfer summary: %.2f MB transferred (elapsed time too small to compute rate)",
                bytes_transferred / (1024 * 1024),
            )
            return
        mb_transferred = bytes_transferred / (1024 * 1024)
        mb_per_second = mb_transferred / elapsed_seconds
        LOG.info(
            "Transfer summary: %.2f MB moved in %.2f s (%.2f MB/s)",
            mb_transferred,
            elapsed_seconds,
            mb_per_second,
        )

    def _copy_with_temp(self, src: Path, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(delete=False, dir=dest.parent, prefix=".tmp_copy_", suffix=dest.suffix) as tmp:
            temp_path = Path(tmp.name)
        try:
            shutil.copy2(src, temp_path)
            temp_path.replace(dest)
        finally:
            if temp_path.exists() and not dest.exists():
                temp_path.unlink(missing_ok=True)

    def _verify_checksum(self, src: Path, dest: Path) -> str:
        src_hash = self._compute_digest(src)
        dest_hash = self._compute_digest(dest)
        if src_hash != dest_hash:
            raise IOError(f"Checksum mismatch for '{src}' (expected {src_hash}, got {dest_hash})")
        return src_hash

    def _compute_digest(self, file_path: Path, chunk_size: int = 1024 * 1024) -> str:
        try:
            hasher = new_hash(self.checksum_algo)
        except ValueError as exc:  # unknown algorithm
            raise ValueError(f"Unsupported checksum algorithm: {self.checksum_algo}") from exc
        with file_path.open("rb") as handle:
            while data := handle.read(chunk_size):
                hasher.update(data)
        return hasher.hexdigest()

    def _verify_completed_destination(
        self, rel_key: str, *, source: Path | None = None
    ) -> bool:
        destination = self.network_dir / Path(rel_key)
        if not destination.is_file():
            return False
        destination_files = self._network_manifest.get("files", {})
        local_files = self._manifest.get("files", {})
        entry = (
            destination_files.get(rel_key, {})
            if isinstance(destination_files, dict)
            else {}
        )
        if (
            (not isinstance(entry, dict) or not entry.get("checksum"))
            and self._resuming_local_journal
        ):
            entry = local_files.get(rel_key, {}) if isinstance(local_files, dict) else {}
        if not isinstance(entry, dict) or not entry.get("checksum"):
            return False
        try:
            checksum = self._compute_digest(destination)
        except OSError:
            return False
        if checksum != entry["checksum"]:
            return False
        if source is not None:
            try:
                if self._compute_digest(source) != checksum:
                    return False
            except OSError:
                return False
        if entry.get("status") == "pending_backup":
            if self.enable_backup_copy:
                backup_path = self.backup_dir / Path(rel_key)
                backup_source = source if source is not None else destination
                try:
                    self._copy_to_backup(backup_source, backup_path)
                    if self._compute_digest(backup_path) != checksum:
                        raise IOError(f"Checksum mismatch for backup '{backup_path}'")
                    self._mark_file(
                        rel_key,
                        status="complete",
                        network_copy=True,
                        backup_copy=True,
                        checksum=checksum,
                        network_path=str(destination),
                        backup_path=str(backup_path),
                    )
                    LOG.info("Completed deferred backup for '%s'", rel_key)
                    return True
                except OSError as exc:
                    self.deferred += 1
                    self._mark_file(
                        rel_key,
                        status="pending_backup",
                        network_copy=True,
                        backup_copy=False,
                        checksum=checksum,
                        network_path=str(destination),
                        backup_error=str(exc),
                    )
                    LOG.warning("Deferred backup remains pending for '%s': %s", rel_key, exc)
                    return True
            self._mark_file(
                rel_key,
                status="pending_backup",
                network_copy=True,
                backup_copy=False,
                checksum=checksum,
                network_path=str(destination),
                **(
                    {"backup_error": entry["backup_error"]}
                    if entry.get("backup_error")
                    else {}
                ),
            )
            return True
        self._mark_file(
            rel_key,
            status="complete",
            network_copy=True,
            backup_copy=bool(entry.get("backup_copy", False)),
            checksum=checksum,
            network_path=str(destination),
            **(
                {"backup_path": entry["backup_path"]}
                if entry.get("backup_path")
                else {}
            ),
        )
        return True

    def _repair_from_backup(self, rel_key: str, backup_path: Path) -> int:
        destination = self.network_dir / Path(rel_key)
        self._copy_with_temp(backup_path, destination)
        checksum = self._verify_checksum(backup_path, destination)
        self._mark_file(
            rel_key,
            status="complete",
            network_copy=True,
            backup_copy=True,
            checksum=checksum,
            network_path=str(destination),
            backup_path=str(backup_path),
        )
        return backup_path.stat().st_size

    def _manifest_identity_matches(self, manifest: Mapping[str, Any]) -> bool:
        for key, expected in (
            ("session_uuid", self.session_uuid),
            ("archive_id", self.archive_id),
        ):
            actual = manifest.get(key)
            if expected is None or actual is None or str(actual) != str(expected):
                return False
        return True

    def _load_destination_run_manifests(
        self,
    ) -> tuple[tuple[Path, Dict[str, Any]] | None, Dict[str, tuple[Path, Dict[str, Any]]]]:
        completed: list[tuple[Path, Dict[str, Any]]] = []
        incomplete: Dict[str, tuple[Path, Dict[str, Any]]] = {}
        metadata_dir = self.network_metadata_dir
        if not metadata_dir.exists():
            return None, incomplete

        for path in sorted(metadata_dir.glob(_RUN_MANIFEST_GLOB)):
            try:
                manifest = self._read_manifest(path)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
                LOG.warning("Ignoring unreadable destination run manifest %s: %s", path, exc)
                continue
            if not self._manifest_identity_matches(manifest):
                continue
            summary = manifest.get("archive_summary", {})
            status = summary.get("status") if isinstance(summary, dict) else None
            if status == "network_complete":
                completed.append((path, manifest))
            elif status in _INCOMPLETE_STATUSES and manifest.get("run_id"):
                incomplete[str(manifest["run_id"])] = (path, manifest)

        return (completed[-1] if completed else None), incomplete

    def _new_manifest(self) -> Dict[str, Any]:
        return {
            "manifest_version": _MANIFEST_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "session_uuid": self.session_uuid,
            "archive_id": self.archive_id,
            "session_dir": str(self.session_dir),
            "network_dir": str(self.network_dir),
            "backup_dir": str(self.backup_dir),
            "files": {},
        }

    def _network_manifest_files(self) -> set[str]:
        return self._manifest_network_files(self._network_manifest)

    @staticmethod
    def _manifest_network_files(manifest: Mapping[str, Any]) -> set[str]:
        files = manifest.get("files", {})
        if not isinstance(files, dict):
            return set()
        return {
            str(rel_key)
            for rel_key, entry in files.items()
            if isinstance(entry, dict) and entry.get("network_copy") is True
        }

    def _copy_to_backup(self, src: Path, backup_path: Path) -> None:
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, backup_path)

    def _mark_file(self, rel_key: str, *, status: str, **fields: Any) -> None:
        entry = {
            "status": status,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        entry.update(fields)
        self._manifest.setdefault("files", {})[rel_key] = entry
        self._manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._persist_manifest()

    def _set_archive_summary(self, **values: Any) -> None:
        """Update and persist the run-level archive summary."""
        self._manifest["archive_summary"] = values
        self._manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._persist_manifest()

    def _finalize_manifest(self, network_expected: set[str]) -> None:
        """Summarize this run and publish an atomic network-side success record."""
        verified = 0
        failed = 0
        pending_backup = 0
        files = self._manifest.get("files", {})

        if not self.dry_run:
            for rel_key in sorted(network_expected):
                entry = files.get(rel_key)
                if not isinstance(entry, dict) or entry.get("network_copy") is not True:
                    failed += 1
                    continue
                status = entry.get("status")
                if status not in {"complete", "pending_backup"}:
                    failed += 1
                    continue
                network_path = entry.get("network_path")
                if not network_path or not Path(str(network_path)).is_file():
                    failed += 1
                    continue
                verified += 1
                if status == "pending_backup":
                    pending_backup += 1

        if self.dry_run:
            status = "dry_run"
        elif not self.enable_network_copy:
            status = "network_disabled"
        elif failed or not network_expected:
            status = "failed"
        else:
            status = "network_complete"

        self._set_archive_summary(
            status=status,
            started_at=self._manifest.get("archive_summary", {}).get("started_at"),
            completed_at=datetime.now(timezone.utc).isoformat(),
            network_selected_files=len(network_expected),
            network_verified_files=verified,
            network_failed_files=failed,
            pending_backup_files=pending_backup,
        )
        self.failed = max(self.failed, failed)

        if self.enable_network_copy and not self.dry_run:
            if self.network_run_manifest_path is None:
                raise RuntimeError("Destination run manifest path was not initialized")
            try:
                self._write_manifest_atomic(self.network_run_manifest_path)
            except OSError as exc:
                if status == "network_complete":
                    raise RuntimeError(
                        "All selected files were archived successfully, but the final "
                        "manifest could not be published. Manually copy "
                        f"{self.manifest_path} to {self.network_run_manifest_path}."
                    ) from exc
                raise
        if status == "network_complete":
            self.network_complete = True

    def _load_manifest(self) -> None:
        data = self._read_manifest(self.manifest_path)
        self._manifest.update(data)
        self._manifest.setdefault("files", {})
        LOG.info("Loaded existing manifest with %s entries", len(self._manifest["files"]))

    @staticmethod
    def _read_manifest(path: Path) -> Dict[str, Any]:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("Manifest format invalid: expected JSON object")
        data.setdefault("files", {})
        return data

    def _persist_manifest(self) -> None:
        self._write_manifest_atomic(self.manifest_path)

    def _write_manifest_atomic(self, destination: Path) -> None:
        """Write the current manifest atomically to *destination*."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            delete=False,
            dir=destination.parent,
            prefix=".manifest_",
            suffix=".json",
            encoding="utf-8",
        ) as tmp:
            json.dump(self._manifest, tmp, indent=2)
            tmp.flush()
            temp_path = Path(tmp.name)
        try:
            for attempt in range(5):
                try:
                    temp_path.replace(destination)
                    return
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.2 * (2**attempt))
        finally:
            temp_path.unlink(missing_ok=True)

    def _prune_empty_directories(self) -> None:
        directories = {
            p
            for p in self.session_dir.rglob("*")
            if p.is_dir()
        }
        for directory in sorted(
            directories,
            key=lambda path: len(path.relative_to(self.session_dir).parts),
            reverse=True,
        ):
            if directory == self.session_dir:
                continue
            try:
                if not any(directory.iterdir()):
                    directory.rmdir()
                    LOG.info("Removed empty directory '%s'", directory)
            except OSError:
                continue


def run_post_acquisition(
    param_file: Union[str, Dict[str, Any]],
    overrides: Optional[Dict[str, Any]] = None,
) -> int:
    required_fields = ["session_dir", "network_dir", "backup_dir"]
    defaults = {
        "include_patterns": ["*"],
        "exclude_patterns": [],
        "checksum_algo": "sha256",
        "dry_run": False,
        "skip_completed": True,
        "max_retries": _DEFAULT_MAX_RETRIES,
        "remove_empty_dirs": False,
    }
    help_texts = {
        "session_dir": "Session output directory to archive",
        "network_dir": "Network destination where files will be copied",
        "backup_dir": "Local directory where originals are moved after verification",
    }

    prompt_func: Callable[..., Any] = param_utils.get_user_input
    merged_overrides: Dict[str, Any] = {}

    if isinstance(param_file, dict):
        merged_overrides.update(param_file)
    if overrides:
        merged_overrides.update(overrides)

    if "prompt_func" in merged_overrides:
        prompt_func = merged_overrides["prompt_func"]

    clean_overrides = {k: v for k, v in merged_overrides.items() if k != "prompt_func"}

    param_path: Optional[str]
    if isinstance(param_file, str):
        param_path = param_file
    else:
        maybe_path = merged_overrides.get("param_file")
        param_path = maybe_path if isinstance(maybe_path, str) else None

    params = param_utils.load_parameters(
        param_file=param_path,
        overrides=clean_overrides,
        required_fields=required_fields,
        defaults=defaults,
        help_texts=help_texts,
        prompt_func=prompt_func,
    )

    params.pop("prompt_func", None)

    archive_id = params.get("archive_id") or params.get("participant_id")
    if not isinstance(archive_id, str) or not archive_id.strip():
        LOG.error(
            "Session archiving requires 'archive_id' or launcher 'participant_id'"
        )
        return 2
    params["archive_id"] = archive_id.strip()

    def _prompt_value(message: str, default_value: Any) -> Any:
        try:
            return prompt_func(message, default_value)
        except TypeError:
            try:
                return prompt_func(message, default_value, type(default_value))
            except TypeError:
                return default_value
        except KeyboardInterrupt:
            raise
        except Exception:
            LOG.info("Input not available for prompt '%s'; using default '%s'", message, default_value)
            return default_value

    def _interpret_bool(value: Any, fallback: bool) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return fallback
        text = str(value).strip().lower()
        if not text:
            return fallback
        if text in {"y", "yes", "true", "1"}:
            return True
        if text in {"n", "no", "false", "0"}:
            return False
        return fallback

    def _prompt_bool(message: str, default: bool = True) -> bool:
        default_token = "yes" if default else "no"
        response = _prompt_value(message, default_token)
        return _interpret_bool(response, default)

    def _prompt_path(message: str, current_value: Path) -> Path:
        response = _prompt_value(message, str(current_value))
        if response is None:
            return current_value
        text = str(response).strip()
        if not text:
            return current_value
        return Path(text).expanduser()

    base_session = params.get("session_dir")
    if not base_session:
        LOG.error("Provide session_dir for session archiving")
        return 2
    session_dir = Path(base_session).expanduser().resolve()

    network_path = params.get("network_dir")
    backup_path = params.get("backup_dir")
    if not network_path or not backup_path:
        LOG.error("Parameters 'network_dir' and 'backup_dir' are required for session archiving")
        return 2

    network_dir = _prompt_path("Confirm network archive directory", Path(str(network_path)).expanduser())
    backup_dir = _prompt_path("Confirm backup directory for originals", Path(str(backup_path)).expanduser())

    params["network_dir"] = str(network_dir)
    params["backup_dir"] = str(backup_dir)

    move_to_network_default = bool(params.get("move_to_network", True))
    copy_to_backup_default = bool(params.get("copy_to_backup", True))

    move_to_network = _prompt_bool(f"Copy data to network destination '{network_dir}'?", move_to_network_default)
    copy_to_backup = _prompt_bool(f"Copy data to backup location '{backup_dir}'?", copy_to_backup_default)

    LOG.info(
        "Transfer confirmations -> network: %s | backup: %s",
        "enabled" if move_to_network else "disabled",
        "enabled" if copy_to_backup else "disabled",
    )

    default_manifest = session_dir / "launcher_metadata" / "session_archiver_manifest.json"
    manifest_value = params.get("manifest_path") or default_manifest
    manifest_path = Path(manifest_value).expanduser()

    routing_manifest_value = params.get("routing_manifest")
    routing_manifest_path = None
    if routing_manifest_value:
        routing_manifest_path = Path(str(routing_manifest_value)).expanduser()

    LOG.info("Starting session archiver")

    if not session_dir.exists():
        LOG.error("Session directory does not exist: %s", session_dir)
        return 2

    if move_to_network:
        try:
            network_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            LOG.error("Cannot access network directory '%s': %s", network_dir, exc)
            return 2
    else:
        LOG.info("Network transfer disabled; skipping network directory creation")

    if copy_to_backup:
        backup_dir.mkdir(parents=True, exist_ok=True)
    else:
        LOG.info("Backup transfer disabled; originals will remain in session directory")

    if move_to_network:
        destination_state = _classify_destination(
            network_dir,
            session_uuid=(
                str(params["session_uuid"])
                if params.get("session_uuid") is not None
                else None
            ),
            archive_id=(
                str(params["archive_id"])
                if params.get("archive_id") is not None
                else None
            ),
        )
        if destination_state != _DESTINATION_EMPTY:
            confirmation = _prompt_value(
                _existing_destination_prompt(destination_state), "no"
            )
            if not _interpret_bool(confirmation, False):
                LOG.warning("Archive cancelled because the destination is not empty")
                return 1

    include_patterns = params.get("include_patterns", defaults["include_patterns"])
    exclude_patterns = params.get("exclude_patterns", defaults["exclude_patterns"])

    archiver = SessionArchiver(
        session_dir=session_dir,
        network_dir=network_dir,
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        checksum_algo=params.get("checksum_algo", defaults["checksum_algo"]),
        include_patterns=include_patterns,
        exclude_patterns=exclude_patterns,
        dry_run=bool(params.get("dry_run", defaults["dry_run"])),
        skip_completed=bool(params.get("skip_completed", defaults["skip_completed"])),
        max_retries=int(params.get("max_retries", defaults["max_retries"])),
        remove_empty_dirs=bool(
            params.get("remove_empty_dirs", defaults["remove_empty_dirs"])
        ),
        enable_network_copy=move_to_network,
        enable_backup_copy=copy_to_backup,
        routing_manifest_path=routing_manifest_path,
        session_uuid=(
            str(params["session_uuid"]) if params.get("session_uuid") is not None else None
        ),
        archive_id=(
            str(params["archive_id"]) if params.get("archive_id") is not None else None
        ),
    )

    LOG.info("Session directory: %s", session_dir)
    LOG.info("Network directory: %s", network_dir)
    LOG.info("Backup directory: %s", backup_dir)
    LOG.info("Manifest path: %s", manifest_path)
    LOG.info(
        "Routing manifest: %s",
        f"{routing_manifest_path} (exists={routing_manifest_path.exists()})" if routing_manifest_path else "None",
    )
    LOG.info("Dry run: %s | Checksum: %s | Retries: %s", archiver.dry_run, archiver.checksum_algo, archiver.max_retries)
    LOG.info("Include patterns: %s", archiver.include_patterns)
    LOG.info("Exclude patterns: %s", archiver.exclude_patterns)
    LOG.info(
        "Effective transfers -> network: %s | backup: %s",
        "enabled" if archiver.enable_network_copy else "disabled",
        "enabled" if archiver.enable_backup_copy else "disabled",
    )

    try:
        archiver.run()
    except KeyboardInterrupt:
        LOG.warning("Archival interrupted by user")
        return 1
    except Exception as exc:  # noqa: BLE001
        LOG.error("Archival failed: %s", exc, exc_info=True)
        return 2

    LOG.info(
        "Archive complete. Copied: %s, Verified: %s, Deferred: %s, Failed: %s",
        archiver.successful,
        archiver.verified,
        archiver.deferred,
        archiver.failed,
    )
    if move_to_network and not archiver.dry_run:
        return 0 if archiver.network_complete else 3
    return 0 if archiver.failed == 0 else 3
