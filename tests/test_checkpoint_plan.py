"""Tests for startup checkpoint-plan collection and validation."""

from __future__ import annotations

import pytest

from openscope_experimental_launcher.utils import checkpoint_plan


def _checkpoint(checkpoint_id, *, expected=None, coordination="tcp", role=None):
    value = {"checkpoint_id": checkpoint_id, "coordination": coordination}
    if expected is not None:
        value["expected_participants"] = expected
    if role is not None:
        value["role"] = role
    if coordination == "tcp":
        value["port"] = 47001
    return checkpoint_plan.CheckpointDeclaration.from_mapping(value)


def _plan(participant, *checkpoints):
    return checkpoint_plan.ParticipantPlan(participant, tuple(checkpoints))


def test_collect_plan_inherits_defaults_and_preserves_pipeline_order():
    plan = checkpoint_plan.collect_participant_plan(
        {
            "participant_id": "behavior",
            "session_sync_role": "master",
            "synchronization_defaults": {
                "coordination": "tcp",
                "expected_participants": ["behavior", "ophys"],
            },
            "pre_acquisition_pipeline": [
                {
                    "module_path": "prepare",
                    "synchronization": {"checkpoint_id": "prepared"},
                }
            ],
            "post_acquisition_pipeline": [
                {
                    "module_path": "archive",
                    "synchronization": {"checkpoint_id": "archived"},
                }
            ],
        }
    )

    assert plan.participant_id == "behavior"
    assert [item.checkpoint_id for item in plan.checkpoints] == ["prepared", "archived"]
    assert plan.checkpoints[0].expected_participants == ("behavior", "ophys")
    assert plan.checkpoints[0].role == "master"


def test_collect_plan_defaults_to_tcp_and_all_handshake_participants():
    plan = checkpoint_plan.collect_participant_plan(
        {
            "participant_id": "behavior",
            "session_sync_role": "master",
            "session_sync_port": 47001,
            "post_acquisition_pipeline": [
                {
                    "module_path": "archive",
                    "synchronization": {"checkpoint_id": "archives-complete"},
                }
            ],
        }
    )

    assert plan.checkpoints[0].coordination == "tcp"
    assert plan.checkpoints[0].expected_participants is None
    assert plan.checkpoints[0].role == "master"
    assert plan.checkpoints[0].port == 47001


def test_expected_participants_default_to_all_handshake_launchers():
    result = checkpoint_plan.validate_checkpoint_plans(
        [
            _plan("behavior", _checkpoint("ready", role="master")),
            _plan("ophys", _checkpoint("ready", role="slave")),
        ]
    )

    assert result.participants == ("behavior", "ophys")
    assert result.checkpoints["ready"] == ("behavior", "ophys")


def test_checkpoint_can_use_participant_subset_and_different_modules_are_irrelevant():
    result = checkpoint_plan.validate_checkpoint_plans(
        [
            _plan(
                "behavior",
                _checkpoint(
                    "ready",
                    expected=["behavior", "ophys"],
                    coordination="shared/path",
                ),
            ),
            _plan(
                "ophys",
                _checkpoint(
                    "ready",
                    expected=["behavior", "ophys"],
                    coordination="shared/path",
                ),
            ),
            _plan("videos"),
        ]
    )

    assert result.checkpoints["ready"] == ("behavior", "ophys")


@pytest.mark.parametrize(
    ("plans", "message"),
    [
        (
            [_plan("same", _checkpoint("ready", role="master")), _plan("same", _checkpoint("ready", role="slave"))],
            "Duplicate synchronization participant_id",
        ),
        (
            [_plan("a", _checkpoint("ready", expected=["a", "missing"], coordination="share")), _plan("b")],
            "unknown participant",
        ),
        (
            [_plan("a", _checkpoint("ready", expected=["a", "b"], coordination="share")), _plan("b")],
            "missing declarations from b",
        ),
        (
            [
                _plan("a", _checkpoint("ready", expected=["a", "b"], coordination="share")),
                _plan("b", _checkpoint("ready", expected=["a", "b", "c"], coordination="share")),
                _plan("c", _checkpoint("ready", expected=["a", "b", "c"], coordination="share")),
            ],
            "inconsistent expected_participants",
        ),
        (
            [_plan("a", _checkpoint("ready", role="slave")), _plan("b", _checkpoint("ready", role="slave"))],
            "exactly one participating master",
        ),
        (
            [
                _plan("a", _checkpoint("ready", role="master")),
                _plan(
                    "b",
                    checkpoint_plan.CheckpointDeclaration.from_mapping(
                        {
                            "checkpoint_id": "ready",
                            "coordination": "tcp",
                            "role": "slave",
                            "port": 47002,
                        }
                    ),
                ),
            ],
            "requires one shared port",
        ),
    ],
)
def test_invalid_plans_fail_before_acquisition(plans, message):
    with pytest.raises(checkpoint_plan.CheckpointPlanError, match=message):
        checkpoint_plan.validate_checkpoint_plans(plans)


def test_reversed_checkpoint_order_reports_cycle_and_launchers():
    with pytest.raises(checkpoint_plan.CheckpointPlanError) as exc_info:
        checkpoint_plan.validate_checkpoint_plans(
            [
                _plan(
                    "a",
                    _checkpoint("chk1", coordination="share"),
                    _checkpoint("chk2", coordination="share"),
                ),
                _plan(
                    "b",
                    _checkpoint("chk2", coordination="share"),
                    _checkpoint("chk1", coordination="share"),
                ),
            ]
        )

    message = str(exc_info.value)
    assert "Checkpoint ordering cycle detected" in message
    assert "chk1" in message and "chk2" in message
    assert "on a" in message and "on b" in message


def test_duplicate_checkpoint_in_one_launcher_is_rejected():
    with pytest.raises(checkpoint_plan.CheckpointPlanError, match="duplicate checkpoint_id"):
        checkpoint_plan.collect_participant_plan(
            {
                "participant_id": "behavior",
                "synchronization_defaults": {"coordination": "share"},
                "pre_acquisition_pipeline": [
                    {"synchronization": {"checkpoint_id": "same"}},
                    {"synchronization": {"checkpoint_id": "same"}},
                ],
            }
        )
