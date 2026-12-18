"""Lightweight TCP coordination for sharing session names across launchers."""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from . import checkpoint_plan


DEFAULT_CHECKPOINT_PORT_START = 50001
DEFAULT_CHECKPOINT_PORT_END = 50099


class JsonChannel:
    """Exchange newline-delimited JSON payloads on a socket."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self._buffer = b""

    def send(self, payload: Dict[str, Any]) -> None:
        message = json.dumps(payload, separators=(",", ":")) + "\n"
        self.sock.sendall(message.encode("utf-8"))

    def receive(self, timeout: float) -> Dict[str, Any]:
        if timeout <= 0:
            raise TimeoutError("JsonChannel.receive timeout must be positive")
        self.sock.settimeout(timeout)
        while b"\n" not in self._buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("Socket closed while waiting for data")
            self._buffer += chunk
        line, remainder = self._buffer.split(b"\n", 1)
        self._buffer = remainder
        return json.loads(line.decode("utf-8"))

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


@dataclass
class MasterConfig:
    bind_host: str
    port: int
    expected_slaves: int
    timeout: float
    ack_timeout: float
    key_param: str
    explicit_key: Optional[str]
    name_param: Optional[str]
    explicit_name: Optional[str]
    node_name: str


@dataclass
class SlaveConfig:
    master_host: str
    port: int
    timeout: float
    ack_timeout: float
    retry_delay: float
    key_param: str
    explicit_key: Optional[str]
    node_name: str


@dataclass
class SessionSyncResult:
    session_name: str
    checkpoint_port: int
    checkpoint_server: socket.socket | None = None


def master_sync(
    params: Dict[str, Any],
    logger: logging.Logger,
    default_session_name: Optional[str] = None,
) -> SessionSyncResult:
    """Run the master side of the session sync protocol."""

    config = _extract_master_config(params)
    session_key = _resolve_session_key(params, config.key_param, config.explicit_key)
    session_name = _resolve_session_name(
        params,
        explicit_value=config.explicit_name,
        name_param=config.name_param,
        fallback=default_session_name,
    )
    if not session_name:
        raise ValueError("session_sync master requires a session name or fallback generator")

    logger.info(
        "Session sync master (%s) using key '%s' and session '%s'",
        config.node_name,
        session_key,
        session_name,
    )

    channels = _await_slaves(config, session_key, logger)
    checkpoint_server: socket.socket | None = None
    try:
        try:
            local_plan = checkpoint_plan.collect_participant_plan(params)
            validated_plan = checkpoint_plan.validate_checkpoint_plans(
                [local_plan]
                + [
                    checkpoint_plan.ParticipantPlan.from_mapping(entry["plan"])
                    for entry in channels
                ]
            )
        except Exception as exc:
            for entry in channels:
                _safe_send(
                    entry["channel"],
                    {"status": "error", "reason": f"checkpoint_plan: {exc}"},
                )
            raise
        checkpoint_server, checkpoint_port = _reserve_checkpoint_server(
            config, params, logger
        )
        params["session_sync_checkpoint_port"] = checkpoint_port
        _store_validated_plan(params, validated_plan)
        _broadcast_session_name(
            channels,
            session_key,
            session_name,
            checkpoint_port,
            config,
            validated_plan,
            logger,
        )
        return SessionSyncResult(
            session_name=str(session_name),
            checkpoint_port=checkpoint_port,
            checkpoint_server=checkpoint_server,
        )
    except Exception:
        if checkpoint_server is not None:
            checkpoint_server.close()
        raise
    finally:
        for entry in channels:
            entry["channel"].close()


def slave_sync(params: Dict[str, Any], logger: logging.Logger) -> SessionSyncResult:
    """Run the slave side of the session sync protocol."""

    config = _extract_slave_config(params)
    session_key = _resolve_session_key(params, config.key_param, config.explicit_key)
    logger.info(
        "Session sync slave (%s) connecting to %s:%d with key '%s'",
        config.node_name,
        config.master_host,
        config.port,
        session_key,
    )

    channel = _connect_with_retry(config, logger)
    if channel is None:
        raise TimeoutError("Unable to connect to session sync master before timeout")

    try:
        local_plan = checkpoint_plan.collect_participant_plan(params)
        channel.send(
            {
                "session_key": session_key,
                "state": "ready",
                "role": "slave",
                "node_name": config.node_name,
                "checkpoint_plan": local_plan.to_dict(),
            }
        )

        announcement = channel.receive(config.ack_timeout)
        if announcement.get("status") != "announce":
            reason = announcement.get("reason") or "unexpected payload"
            raise RuntimeError(f"Session sync master rejected startup: {reason}")
        if announcement.get("session_key") != session_key:
            raise RuntimeError("Session sync master announced mismatched session key")

        session_name = announcement.get("session_name")
        if not session_name:
            raise RuntimeError("Session sync master did not provide a session name")
        checkpoint_port = _checkpoint_port_from_announcement(announcement)
        raw_validated_plan = announcement.get("checkpoint_plan")
        if not isinstance(raw_validated_plan, dict):
            raise RuntimeError("Session sync master did not provide a checkpoint plan")
        validated_plan = checkpoint_plan.ValidatedCheckpointPlan.from_mapping(
            raw_validated_plan
        )
        params["session_sync_checkpoint_port"] = checkpoint_port
        _store_validated_plan(params, validated_plan)

        channel.send(
            {
                "status": "ack",
                "session_name": session_name,
                "node_name": config.node_name,
                "checkpoint_port": checkpoint_port,
            }
        )

        completion = channel.receive(config.ack_timeout)
        if completion.get("status") != "complete":
            raise RuntimeError("Session sync master did not send completion signal")

        logger.info(
            "Session sync slave (%s) adopted session '%s'",
            config.node_name,
            session_name,
        )
        return SessionSyncResult(
            session_name=str(session_name),
            checkpoint_port=checkpoint_port,
        )
    finally:
        channel.close()


def _resolve_session_key(params: Dict[str, Any], key_param: str, explicit: Optional[str]) -> str:
    if explicit:
        return str(explicit)
    candidate = params.get(key_param)
    if not candidate:
        raise ValueError(f"Missing session key parameter '{key_param}' for session sync")
    return str(candidate)


def _resolve_session_name(
    params: Dict[str, Any],
    explicit_value: Optional[str],
    name_param: Optional[str],
    fallback: Optional[str],
) -> Optional[str]:
    if explicit_value:
        return str(explicit_value)
    if name_param and params.get(name_param):
        return str(params[name_param])
    if fallback:
        return str(fallback)
    folder = params.get("output_session_folder")
    if folder:
        return os.path.basename(os.path.abspath(str(folder)))
    candidate = params.get("session_uuid") or params.get("subject_id")
    if candidate:
        return str(candidate)
    return None


def _reserve_checkpoint_server(
    config: MasterConfig,
    params: Dict[str, Any],
    logger: logging.Logger,
) -> tuple[socket.socket, int]:
    explicit_port = params.get("session_sync_checkpoint_port")
    if explicit_port is not None and int(explicit_port) != config.port:
        candidate_ports = (int(explicit_port),)
    else:
        candidate_ports = tuple(
            port
            for port in range(
                DEFAULT_CHECKPOINT_PORT_START,
                DEFAULT_CHECKPOINT_PORT_END + 1,
            )
            if port != config.port
        )

    for port in candidate_ports:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                server.setsockopt(
                    socket.SOL_SOCKET,
                    socket.SO_EXCLUSIVEADDRUSE,
                    1,
                )
            server.bind((config.bind_host, port))
        except OSError:
            server.close()
            if explicit_port is not None and int(explicit_port) != config.port:
                raise
            continue
        logger.info(
            "Reserved checkpoint synchronization port %d for this session",
            port,
        )
        return server, port

    raise OSError(
        "No checkpoint synchronization port is available in the default "
        f"range {DEFAULT_CHECKPOINT_PORT_START}-{DEFAULT_CHECKPOINT_PORT_END}"
    )


def _checkpoint_port_from_announcement(announcement: Dict[str, Any]) -> int:
    raw_port = announcement.get("checkpoint_port")
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "Session sync master did not provide a valid checkpoint port"
        ) from exc
    if not 1 <= port <= 65535:
        raise RuntimeError("Session sync master provided an invalid checkpoint port")
    return port


def _extract_master_config(params: Dict[str, Any]) -> MasterConfig:
    port = params.get("session_sync_port")
    expected = params.get("session_sync_expected_slaves")
    if not port:
        raise ValueError("session_sync_port must be provided for session sync master")
    if not expected:
        raise ValueError("session_sync_expected_slaves must be provided for session sync master")
    timeout = float(params.get("session_sync_timeout_sec", 300.0))
    ack_timeout = float(params.get("session_sync_ack_timeout_sec", 300.0))
    if timeout <= 0 or ack_timeout <= 0:
        raise ValueError("Session sync timeouts must be positive values")

    return MasterConfig(
        bind_host=str(params.get("session_sync_bind_host", "0.0.0.0")),
        port=int(port),
        expected_slaves=int(expected),
        timeout=timeout,
        ack_timeout=ack_timeout,
        key_param=str(params.get("session_sync_key_param", "subject_id")),
        explicit_key=params.get("session_sync_session_key"),
        name_param=params.get("session_sync_name_param", "session_uuid"),
        explicit_name=params.get("session_sync_session_name"),
        node_name=str(params.get("session_sync_node_name", socket.gethostname())),
    )


def _extract_slave_config(params: Dict[str, Any]) -> SlaveConfig:
    host = params.get("session_sync_master_host")
    port = params.get("session_sync_port")
    if not host or not port:
        raise ValueError(
            "session_sync_master_host and session_sync_port must be provided for session sync slave"
        )
    timeout = float(params.get("session_sync_timeout_sec", 300.0))
    ack_timeout = float(params.get("session_sync_ack_timeout_sec", 300.0))
    retry_delay = float(params.get("session_sync_retry_delay_sec", 1.0))
    if timeout <= 0 or ack_timeout <= 0 or retry_delay <= 0:
        raise ValueError("Session sync slave timeouts/delays must be positive values")

    return SlaveConfig(
        master_host=str(host),
        port=int(port),
        timeout=timeout,
        ack_timeout=ack_timeout,
        retry_delay=retry_delay,
        key_param=str(params.get("session_sync_key_param", "subject_id")),
        explicit_key=params.get("session_sync_session_key"),
        node_name=str(params.get("session_sync_node_name", socket.gethostname())),
    )


def _await_slaves(
    config: MasterConfig,
    session_key: str,
    logger: logging.Logger,
) -> List[Dict[str, Any]]:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind((config.bind_host, config.port))
    except OSError as err:
        if getattr(err, "winerror", None) == 10049:
            raise OSError(
                "session_sync_bind_host must be a local interface address on this machine. "
                "Use '0.0.0.0' to listen on all interfaces, '127.0.0.1' for localhost-only, or "
                "set it to the machine's own IP (not the remote peer)."
            ) from err
        raise
    server.listen(config.expected_slaves)
    logger.warning(
        "Session sync master waiting on %s:%d for %d slave(s) (timeout %.0fs)",
        config.bind_host,
        config.port,
        config.expected_slaves,
        config.timeout,
    )

    deadline = time.time() + config.timeout
    channels: List[Dict[str, Any]] = []
    try:
        next_status = time.time() + 10.0
        while len(channels) < config.expected_slaves:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for {config.expected_slaves} session sync slave(s)"
                )
            server.settimeout(remaining)
            conn, addr = server.accept()
            channel = JsonChannel(conn)
            try:
                payload = channel.receive(config.ack_timeout)
            except Exception as err:
                logger.warning("Failed to read handshake from %s: %s", addr, err)
                channel.close()
                continue

            node_name = str(payload.get("node_name") or addr)
            if payload.get("session_key") != session_key:
                logger.warning(
                    "Session sync slave %s provided mismatched key; rejecting connection",
                    node_name,
                )
                _safe_send(channel, {"status": "error", "reason": "session_key_mismatch"})
                channel.close()
                continue

            if payload.get("state") != "ready":
                logger.warning(
                    "Session sync slave %s missing ready state; rejecting connection",
                    node_name,
                )
                _safe_send(channel, {"status": "error", "reason": "invalid_state"})
                channel.close()
                continue

            logger.info("Session sync slave %s connected from %s", node_name, addr)
            raw_plan = payload.get("checkpoint_plan")
            if not isinstance(raw_plan, dict):
                logger.warning(
                    "Session sync slave %s omitted checkpoint plan; rejecting connection",
                    node_name,
                )
                _safe_send(channel, {"status": "error", "reason": "missing_checkpoint_plan"})
                channel.close()
                continue
            channels.append({"channel": channel, "node": node_name, "plan": raw_plan})

            if time.time() >= next_status and len(channels) < config.expected_slaves:
                logger.warning(
                    "Session sync master still waiting: %d/%d slave(s) connected (%.0fs remaining)",
                    len(channels),
                    config.expected_slaves,
                    max(deadline - time.time(), 0),
                )
                next_status = time.time() + 10.0
        return channels
    finally:
        server.close()


def _broadcast_session_name(
    channels: List[Dict[str, Any]],
    session_key: str,
    session_name: str,
    checkpoint_port: int,
    config: MasterConfig,
    validated_plan: checkpoint_plan.ValidatedCheckpointPlan,
    logger: logging.Logger,
) -> None:
    announcement = {
        "status": "announce",
        "session_key": session_key,
        "session_name": session_name,
        "expected_slaves": config.expected_slaves,
        "master": config.node_name,
        "checkpoint_port": checkpoint_port,
        "checkpoint_plan": validated_plan.to_dict(),
    }
    for entry in channels:
        entry["channel"].send(announcement)

    acknowledgements: List[str] = []
    try:
        for entry in channels:
            response = entry["channel"].receive(config.ack_timeout)
            if (
                response.get("status") != "ack"
                or response.get("session_name") != session_name
                or response.get("checkpoint_port") != checkpoint_port
            ):
                raise RuntimeError(
                    f"Session sync slave {entry['node']} failed to acknowledge "
                    "the session name and checkpoint port"
                )
            acknowledgements.append(entry["node"])
            logger.info(
                "Session sync slave %s acknowledged session '%s'",
                entry["node"],
                session_name,
            )
    except Exception as err:
        error_payload = {"status": "error", "reason": str(err)}
        for entry in channels:
            _safe_send(entry["channel"], error_payload)
        raise

    release = {"status": "complete", "session_name": session_name}
    for entry in channels:
        entry["channel"].send(release)

    logger.info(
        "Session sync master received acknowledgements from: %s",
        ", ".join(acknowledgements),
    )


def _connect_with_retry(config: SlaveConfig, logger: logging.Logger) -> Optional[JsonChannel]:
    deadline = time.time() + config.timeout
    last_error: Optional[Exception] = None
    next_status = time.time()
    while time.time() < deadline:
        if time.time() >= next_status:
            logger.warning(
                "Session sync slave waiting for master %s:%d (%.0fs remaining)",
                config.master_host,
                config.port,
                max(deadline - time.time(), 0),
            )
            next_status = time.time() + 10.0
        try:
            remaining = max(deadline - time.time(), 0.1)
            sock = socket.create_connection((config.master_host, config.port), timeout=remaining)
            logger.info("Session sync slave connected to master")
            return JsonChannel(sock)
        except Exception as err:
            last_error = err
            logger.debug("Session sync slave connection attempt failed: %s", err)
            sleep_time = min(config.retry_delay, max(deadline - time.time(), 0.1))
            time.sleep(sleep_time)
    if last_error:
        logger.error("Session sync slave failed to connect: %s", last_error)
    return None


def _safe_send(channel: JsonChannel, payload: Dict[str, Any]) -> None:
    try:
        channel.send(payload)
    except Exception:
        pass


def _store_validated_plan(
    params: Dict[str, Any],
    plan: checkpoint_plan.ValidatedCheckpointPlan,
) -> None:
    """Expose validated startup facts to runtime checkpoint resolution."""
    params["_synchronization_participants"] = list(plan.participants)
    params["_validated_synchronization_plan"] = plan.to_dict()
