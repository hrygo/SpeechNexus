"""「未知占住唯一槽位」在运维面如何被看见(#1322)。

一个提交结果未知的租约会被置为 quarantined,它占住的槽位仍然计入准入算术
(``held_slots + quarantined_slots + extra > max_slots``),而 429 只说
``job_capacity_exhausted``。单槽部署下,这意味着一次未知结果就把整台机器关掉,
而运维从响应里看不出是哪个租约、要跑什么命令才能解开。

本模块是这条句子与那份投影的唯一定义点:

* 准入拒绝(429 ``detail``)与就绪报告(``AdmissionReadiness.detail`` / ``quarantine``)
  都调用 :func:`quarantine_clause`,不各自拼一句话;
* 释放命令与参数只在这里出现一次,``speechnexus-quarantine-release`` 的 ``--operation``
  是必填参数,所以句子必须点名具体 operation,而不是让运维去猜。

语义边界(不要混用):quarantined 槽位表示「这个提交的结果未知,系统不敢当作没发生」,
它**不是**「算力仍在跑」的证据;释放它需要运维自己给出「实例从未执行过这次提交」的证据。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 释放隔离租约的唯一入口(``backend/pyproject.toml`` 的 console script)。
QUARANTINE_RELEASE_COMMAND = "speechnexus-quarantine-release"
#: 释放时要求运维声明的理由;默认值即「已核实实例从未执行这次提交」。
QUARANTINE_RELEASE_REASON = "operator_verified_instance_terminated"


@dataclass(frozen=True)
class QuarantinedLease:
    """One lease whose commit outcome is unknown, with what an operator needs to act."""

    lease_id: str
    operation_id: str
    attempt_id: str
    instance_id: str
    instance_generation: int
    reserved_slots: int
    observed_at_us: int | None

    @property
    def check_command(self) -> str:
        return (
            f"{QUARANTINE_RELEASE_COMMAND} --operation {self.operation_id} "
            f"--reason {QUARANTINE_RELEASE_REASON} --check"
        )

    @property
    def confirm_command(self) -> str:
        return (
            f"{QUARANTINE_RELEASE_COMMAND} --operation {self.operation_id} "
            f"--reason {QUARANTINE_RELEASE_REASON} --confirm"
        )


def quarantined_leases_for(
    leases: tuple[QuarantinedLease, ...],
    *,
    instance_id: str | None = None,
    instance_generation: int | None = None,
) -> tuple[QuarantinedLease, ...]:
    """The leases of one instance generation (or all of them when no instance is given)."""
    if instance_id is None or instance_generation is None:
        return leases
    return tuple(
        lease
        for lease in leases
        if lease.instance_id == instance_id and lease.instance_generation == instance_generation
    )


def quarantine_clause(
    *,
    instance_id: str,
    instance_generation: int,
    max_slots: int,
    held_slots: int,
    quarantined_slots: int,
    leases: tuple[QuarantinedLease, ...],
) -> str:
    """One actionable sentence: how many slots are quarantined, and how to release them.

    Called from both the create refusal and the readiness report so the two answers
    cannot drift: the numbers come from the same counters admission charges, and the
    command comes from :data:`QUARANTINE_RELEASE_COMMAND` only.
    """
    selected = quarantined_leases_for(
        leases, instance_id=instance_id, instance_generation=instance_generation
    )
    operations = sorted({lease.operation_id for lease in selected})
    if operations:
        named = ", ".join(operations)
        command = (
            f"`{QUARANTINE_RELEASE_COMMAND} --operation <operation> "
            f"--reason {QUARANTINE_RELEASE_REASON} --check` then the same with `--confirm`"
            f" (quarantined operations: {named})"
        )
    else:
        # The counters say slots are quarantined but the lease rows could not be read
        # in this projection; the report still names the command, never a bare number.
        command = (
            f"`{QUARANTINE_RELEASE_COMMAND} --operation <operation> "
            f"--reason {QUARANTINE_RELEASE_REASON} --check` then the same with `--confirm`"
        )
    return (
        f"{quarantined_slots} of {max_slots} slot(s) on instance {instance_id} "
        f"generation {instance_generation} are quarantined by unresolved commits "
        f"(held {held_slots}): retrying cannot free a quarantined slot; release it with "
        f"{command}."
    )


__all__ = [
    "QUARANTINE_RELEASE_COMMAND",
    "QUARANTINE_RELEASE_REASON",
    "QuarantinedLease",
    "quarantine_clause",
    "quarantined_leases_for",
]
