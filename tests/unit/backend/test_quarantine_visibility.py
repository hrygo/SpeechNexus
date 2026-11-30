"""#1322: quarantined slots must be visible where an operator looks, with a command."""

from __future__ import annotations

from speechnexus_backend.speech.domain.quarantine_visibility import (
    QUARANTINE_RELEASE_COMMAND,
    QuarantinedLease,
    quarantine_clause,
    quarantined_leases_for,
)

LEASE = QuarantinedLease(
    lease_id="lease-1",
    operation_id="job-1",
    attempt_id="attempt-1",
    instance_id="instance-asr-1",
    instance_generation=11,
    reserved_slots=1,
    observed_at_us=1_700_000_000_000_000,
)
OTHER = QuarantinedLease(
    lease_id="lease-2",
    operation_id="job-2",
    attempt_id="attempt-2",
    instance_id="instance-asr-2",
    instance_generation=3,
    reserved_slots=1,
    observed_at_us=None,
)


def test_the_clause_names_the_slots_and_the_release_command() -> None:
    sentence = quarantine_clause(
        instance_id="instance-asr-1",
        instance_generation=11,
        max_slots=1,
        held_slots=0,
        quarantined_slots=1,
        leases=(LEASE, OTHER),
    )
    assert "1 of 1 slot(s)" in sentence
    assert "instance-asr-1" in sentence
    assert "held 0" in sentence
    assert QUARANTINE_RELEASE_COMMAND in sentence
    # 释放命令的 ``--operation`` 是必填参数,所以句子必须点名具体 operation。
    assert "job-1" in sentence
    assert "--check" in sentence and "--confirm" in sentence
    # 另一台实例的隔离租约不属于这句话。
    assert "job-2" not in sentence


def test_the_clause_still_names_the_command_when_the_lease_rows_are_absent() -> None:
    # 计数器说占用、但这次投影读不到租约行:仍要给命令,不能只给一个数字。
    sentence = quarantine_clause(
        instance_id="instance-asr-1",
        instance_generation=11,
        max_slots=2,
        held_slots=1,
        quarantined_slots=1,
        leases=(),
    )
    assert QUARANTINE_RELEASE_COMMAND in sentence
    assert "<operation>" in sentence


def test_leases_are_selected_by_instance_generation() -> None:
    selected = quarantined_leases_for(
        (LEASE, OTHER), instance_id="instance-asr-2", instance_generation=3
    )
    assert selected == (OTHER,)
    assert quarantined_leases_for((LEASE, OTHER)) == (LEASE, OTHER)


def test_a_lease_exposes_the_two_executable_commands() -> None:
    # ``--check`` 是只读预演,``--confirm`` 才写账本;两者都点名同一个 operation。
    assert LEASE.check_command.endswith("--check")
    assert LEASE.confirm_command.endswith("--confirm")
    assert LEASE.check_command.startswith(f"{QUARANTINE_RELEASE_COMMAND} --operation job-1")


# --- the projection an operator reads (readiness document + 429 detail) ------------

from speechnexus_backend.speech.domain.admission import AdmissionQuota  # noqa: E402
from speechnexus_backend.speech.domain.job_admission_readiness import (  # noqa: E402
    AdmissionReadinessCause,
    ReadinessInstanceReport,
    admitted_readiness,
    refused_readiness,
)
from speechnexus_backend.speech.interfaces.http.jobs import (  # noqa: E402
    public_admission_readiness,
)

QUARANTINED_INSTANCE = ReadinessInstanceReport(
    "instance-asr-1",
    11,
    "valid",
    1_800_000_000_000_000,
    3600,
    1,
    0,
    1,
)
HEALTHY_INSTANCE = ReadinessInstanceReport(
    "instance-asr-1",
    11,
    "valid",
    1_800_000_000_000_000,
    3600,
    1,
    0,
    0,
)
QUOTA = AdmissionQuota("workspace-default", 8, 0, 0, "policy-1", 2)


def test_the_projection_names_the_quarantined_slots_and_the_command() -> None:
    report = refused_readiness(
        AdmissionReadinessCause.CAPACITY_EXHAUSTED,
        workspace_id="workspace-default",
        now_us=1_700_000_000_000_000,
        instances=(QUARANTINED_INSTANCE,),
        quota=QUOTA,
        quarantine=(LEASE,),
    )
    wire = public_admission_readiness(report)
    # 契约里已经声明的机器可读数字就是每实例的 quarantined_slots。
    assert wire["instances"][0]["quarantined_slots"] == 1
    assert wire["instances"][0]["held_slots"] == 0
    # 「因它而被拒」:句子与拒绝码一起出现,并点名实例与可执行命令。
    assert wire["cause"] == "capacity_exhausted"
    assert wire["detail"] is not None
    assert "instance-asr-1" in wire["detail"]
    assert QUARANTINE_RELEASE_COMMAND in wire["detail"]
    assert "job-1" in wire["detail"]


def test_a_healthy_projection_carries_no_quarantine_sentence() -> None:
    report = admitted_readiness(
        workspace_id="workspace-default",
        now_us=1_700_000_000_000_000,
        instances=(HEALTHY_INSTANCE,),
        quota=QUOTA,
    )
    wire = public_admission_readiness(report)
    assert wire["status"] == "admitting"
    assert wire["instances"][0]["quarantined_slots"] == 0
    assert wire["detail"] is None


def test_a_capacity_refusal_without_quarantine_names_no_release_command() -> None:
    """The other direction: a machine full of *held* slots must not get a release hint.

    A sentence appended to every capacity refusal would be noise that trains operators
    to ignore it, and it would name a command with nothing to release.
    """
    held_instance = ReadinessInstanceReport(
        "instance-asr-1",
        11,
        "valid",
        1_800_000_000_000_000,
        3600,
        1,
        1,
        0,
    )
    report = refused_readiness(
        AdmissionReadinessCause.CAPACITY_EXHAUSTED,
        workspace_id="workspace-default",
        now_us=1_700_000_000_000_000,
        instances=(held_instance,),
        quota=QUOTA,
    )
    wire = public_admission_readiness(report)
    assert wire["cause"] == "capacity_exhausted"
    assert wire["detail"] is not None
    assert QUARANTINE_RELEASE_COMMAND not in wire["detail"]
