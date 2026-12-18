"""Collect and validate cross-launcher checkpoint plans before acquisition."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence


class CheckpointPlanError(ValueError):
    """Raised when launcher checkpoint declarations cannot safely execute."""


@dataclass(frozen=True)
class CheckpointDeclaration:
    """One checkpoint occurrence in a launcher's pipeline."""

    checkpoint_id: str
    expected_participants: tuple[str, ...] | None
    coordination: str
    role: str | None
    port: int | None

    def to_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "checkpoint_id": self.checkpoint_id,
            "coordination": self.coordination,
        }
        if self.expected_participants is not None:
            value["expected_participants"] = list(self.expected_participants)
        if self.role is not None:
            value["role"] = self.role
        if self.port is not None:
            value["port"] = self.port
        return value

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CheckpointDeclaration":
        checkpoint_id = _required_text(value, "checkpoint_id")
        coordination = _required_text(value, "coordination")
        raw_expected = value.get("expected_participants")
        expected: tuple[str, ...] | None = None
        if raw_expected is not None:
            expected = _participant_list(raw_expected, checkpoint_id)
        raw_role = value.get("role")
        role = str(raw_role).strip().lower() if raw_role is not None else None
        if role not in {None, "master", "slave"}:
            raise CheckpointPlanError(
                f"Checkpoint {checkpoint_id!r} role must be 'master' or 'slave'"
            )
        raw_port = value.get("port")
        try:
            port = int(raw_port) if raw_port is not None else None
        except (TypeError, ValueError) as exc:
            raise CheckpointPlanError(
                f"Checkpoint {checkpoint_id!r} port must be an integer"
            ) from exc
        if port is not None and not 1 <= port <= 65535:
            raise CheckpointPlanError(
                f"Checkpoint {checkpoint_id!r} port must be between 1 and 65535"
            )
        return cls(checkpoint_id, expected, coordination, role, port)


@dataclass(frozen=True)
class ParticipantPlan:
    """The ordered checkpoints declared by one launcher."""

    participant_id: str | None
    checkpoints: tuple[CheckpointDeclaration, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "participant_id": self.participant_id,
            "checkpoints": [checkpoint.to_dict() for checkpoint in self.checkpoints],
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ParticipantPlan":
        raw_participant = value.get("participant_id")
        participant_id = (
            str(raw_participant).strip() if raw_participant is not None else None
        )
        raw_checkpoints = value.get("checkpoints")
        if not isinstance(raw_checkpoints, list):
            raise CheckpointPlanError("Checkpoint plan checkpoints must be a list")
        checkpoints = tuple(
            CheckpointDeclaration.from_mapping(item)
            for item in raw_checkpoints
            if isinstance(item, Mapping)
        )
        if len(checkpoints) != len(raw_checkpoints):
            raise CheckpointPlanError("Each checkpoint declaration must be an object")
        _reject_duplicate_checkpoints(participant_id, checkpoints)
        return cls(participant_id or None, checkpoints)


@dataclass(frozen=True)
class ValidatedCheckpointPlan:
    """A complete, consistent checkpoint plan shared by all launchers."""

    participants: tuple[str, ...]
    checkpoints: Mapping[str, tuple[str, ...]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "participants": list(self.participants),
            "checkpoints": {
                checkpoint_id: list(participants)
                for checkpoint_id, participants in self.checkpoints.items()
            },
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ValidatedCheckpointPlan":
        raw_participants = value.get("participants")
        if not isinstance(raw_participants, (list, tuple)):
            raise CheckpointPlanError("Validated checkpoint plan participants must be a list")
        participants = tuple(str(item).strip() for item in raw_participants)
        if any(not item for item in participants) or len(set(participants)) != len(participants):
            raise CheckpointPlanError(
                "Validated checkpoint plan participants must be unique nonempty strings"
            )
        raw_checkpoints = value.get("checkpoints")
        if not isinstance(raw_checkpoints, Mapping):
            raise CheckpointPlanError("Validated checkpoint plan is missing checkpoints")
        checkpoints = {
            str(checkpoint_id): _participant_list(expected, str(checkpoint_id))
            for checkpoint_id, expected in raw_checkpoints.items()
        }
        return cls(participants, checkpoints)


def collect_participant_plan(params: Mapping[str, Any]) -> ParticipantPlan:
    """Collect ordered checkpoint declarations from both pipeline stages."""
    participant_id = str(params.get("participant_id") or "").strip() or None
    raw_defaults = params.get("synchronization_defaults")
    if raw_defaults is None:
        defaults: Mapping[str, Any] = {}
    elif isinstance(raw_defaults, Mapping):
        defaults = raw_defaults
    else:
        raise CheckpointPlanError("synchronization_defaults must be an object")

    checkpoints: list[CheckpointDeclaration] = []
    for stage_name in ("pre_acquisition_pipeline", "post_acquisition_pipeline"):
        pipeline = params.get(stage_name) or []
        if not isinstance(pipeline, list):
            continue
        for entry in pipeline:
            if not isinstance(entry, Mapping) or "synchronization" not in entry:
                continue
            raw_settings = entry.get("synchronization")
            if not isinstance(raw_settings, Mapping):
                raise CheckpointPlanError(
                    f"{stage_name} synchronization must be an object"
                )
            merged = dict(defaults)
            merged.update(raw_settings)
            merged.setdefault("coordination", "tcp")
            if "role" not in merged:
                merged["role"] = params.get("session_sync_role")
            if str(merged.get("coordination") or "").casefold() == "tcp" and "port" not in merged:
                merged["port"] = (
                    params.get("session_sync_checkpoint_port")
                    or params.get("session_sync_port")
                )
            checkpoints.append(CheckpointDeclaration.from_mapping(merged))

    _reject_duplicate_checkpoints(participant_id, checkpoints)
    if checkpoints and participant_id is None:
        raise CheckpointPlanError(
            "participant_id is required when a launcher declares synchronization checkpoints"
        )
    return ParticipantPlan(participant_id, tuple(checkpoints))


def validate_checkpoint_plans(
    plans: Sequence[ParticipantPlan],
) -> ValidatedCheckpointPlan:
    """Validate identities, declarations, participant sets, and checkpoint order."""
    if not plans:
        return ValidatedCheckpointPlan((), {})
    if not any(plan.checkpoints for plan in plans):
        participants = tuple(
            plan.participant_id for plan in plans if plan.participant_id is not None
        )
        return ValidatedCheckpointPlan(participants, {})

    missing_identity = [index for index, plan in enumerate(plans) if not plan.participant_id]
    if missing_identity:
        raise CheckpointPlanError(
            "Every launcher in a synchronized session requires participant_id when "
            "any launcher declares checkpoints"
        )
    participant_ids = tuple(plan.participant_id for plan in plans)
    assert all(participant_ids)
    if len(set(participant_ids)) != len(participant_ids):
        duplicates = _duplicates(participant_ids)
        raise CheckpointPlanError(
            "Duplicate synchronization participant_id value(s): "
            + ", ".join(duplicates)
        )
    known = set(participant_ids)

    declarations: dict[str, list[tuple[str, CheckpointDeclaration]]] = {}
    for plan in plans:
        assert plan.participant_id is not None
        for declaration in plan.checkpoints:
            declarations.setdefault(declaration.checkpoint_id, []).append(
                (plan.participant_id, declaration)
            )

    resolved: dict[str, tuple[str, ...]] = {}
    for checkpoint_id, entries in declarations.items():
        participant_sets = {
            tuple(sorted(declaration.expected_participants or participant_ids))
            for _, declaration in entries
        }
        if len(participant_sets) != 1:
            raise CheckpointPlanError(
                f"Checkpoint {checkpoint_id!r} has inconsistent expected_participants"
            )
        expected = next(iter(participant_sets))
        unknown = set(expected) - known
        if unknown:
            raise CheckpointPlanError(
                f"Checkpoint {checkpoint_id!r} references unknown participant(s): "
                + ", ".join(sorted(unknown))
            )
        declaring = {participant for participant, _ in entries}
        if declaring != set(expected):
            missing = set(expected) - declaring
            unexpected = declaring - set(expected)
            details = []
            if missing:
                details.append("missing declarations from " + ", ".join(sorted(missing)))
            if unexpected:
                details.append(
                    "declared by non-participants " + ", ".join(sorted(unexpected))
                )
            raise CheckpointPlanError(
                f"Checkpoint {checkpoint_id!r} is inconsistent: " + "; ".join(details)
            )

        coordinations = {_normalize_coordination(item.coordination) for _, item in entries}
        if len(coordinations) != 1:
            raise CheckpointPlanError(
                f"Checkpoint {checkpoint_id!r} has inconsistent coordination settings"
            )
        if next(iter(coordinations)) == "tcp":
            masters = [
                participant
                for participant, declaration in entries
                if declaration.role == "master"
            ]
            if len(masters) != 1:
                raise CheckpointPlanError(
                    f"TCP checkpoint {checkpoint_id!r} requires exactly one participating master"
                )
            missing_roles = [
                participant
                for participant, declaration in entries
                if declaration.role not in {"master", "slave"}
            ]
            if missing_roles:
                raise CheckpointPlanError(
                    f"TCP checkpoint {checkpoint_id!r} is missing roles for: "
                    + ", ".join(sorted(missing_roles))
                )
            ports = {declaration.port for _, declaration in entries}
            if None in ports or len(ports) != 1:
                raise CheckpointPlanError(
                    f"TCP checkpoint {checkpoint_id!r} requires one shared port"
                )
        resolved[checkpoint_id] = expected

    _validate_acyclic_order(plans)
    return ValidatedCheckpointPlan(tuple(participant_ids), resolved)


def _validate_acyclic_order(plans: Sequence[ParticipantPlan]) -> None:
    nodes = {
        checkpoint.checkpoint_id
        for plan in plans
        for checkpoint in plan.checkpoints
    }
    edges: dict[str, set[str]] = {node: set() for node in nodes}
    indegree = {node: 0 for node in nodes}
    edge_sources: dict[tuple[str, str], set[str]] = {}
    for plan in plans:
        participant = plan.participant_id or "<unknown>"
        ids = [checkpoint.checkpoint_id for checkpoint in plan.checkpoints]
        for before, after in zip(ids, ids[1:]):
            edge_sources.setdefault((before, after), set()).add(participant)
            if after not in edges[before]:
                edges[before].add(after)
                indegree[after] += 1

    ready = [node for node, count in indegree.items() if count == 0]
    visited = 0
    while ready:
        node = ready.pop()
        visited += 1
        for successor in edges[node]:
            indegree[successor] -= 1
            if indegree[successor] == 0:
                ready.append(successor)
    if visited == len(nodes):
        return

    cycle = _find_cycle(edges)
    cycle_text = " -> ".join(cycle)
    supporting = []
    for before, after in zip(cycle, cycle[1:]):
        launchers = ", ".join(sorted(edge_sources.get((before, after), ())))
        supporting.append(f"{before} before {after} on {launchers}")
    raise CheckpointPlanError(
        f"Checkpoint ordering cycle detected: {cycle_text}. "
        + "; ".join(supporting)
    )


def _find_cycle(edges: Mapping[str, set[str]]) -> list[str]:
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for successor in edges[node]:
            if state.get(successor, 0) == 0:
                found = visit(successor)
                if found:
                    return found
            elif state.get(successor) == 1:
                index = stack.index(successor)
                return stack[index:] + [successor]
        stack.pop()
        state[node] = 2
        return None

    for node in edges:
        if state.get(node, 0) == 0:
            found = visit(node)
            if found:
                return found
    return []


def _reject_duplicate_checkpoints(
    participant_id: str | None,
    checkpoints: Iterable[CheckpointDeclaration],
) -> None:
    ids = [checkpoint.checkpoint_id for checkpoint in checkpoints]
    duplicates = _duplicates(ids)
    if duplicates:
        raise CheckpointPlanError(
            f"Launcher {participant_id or '<unnamed>'!r} declares duplicate checkpoint_id "
            + ", ".join(duplicates)
        )


def _participant_list(value: Any, context: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not value:
        raise CheckpointPlanError(
            f"{context!r} expected_participants must be a nonempty list"
        )
    participants = tuple(str(item).strip() for item in value)
    if any(not item for item in participants):
        raise CheckpointPlanError(f"{context!r} contains an empty participant")
    if len(set(participants)) != len(participants):
        raise CheckpointPlanError(f"{context!r} contains duplicate participants")
    return participants


def _required_text(value: Mapping[str, Any], key: str) -> str:
    text = str(value.get(key) or "").strip()
    if not text:
        raise CheckpointPlanError(f"{key} is required")
    return text


def _normalize_coordination(value: str) -> str:
    return "tcp" if value.casefold() == "tcp" else value


def _duplicates(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    return sorted(duplicates)
