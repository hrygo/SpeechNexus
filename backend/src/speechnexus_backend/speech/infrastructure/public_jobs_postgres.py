"""Authoritative public Job facts and one bounded atomic create transaction."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Protocol, cast

from speechnexus_backend.speech.application.public_jobs import (
    BindingFact,
    ModelBindingError,
    VoiceDraftRevisionFact,
    WorkspaceFact,
    require_pinned_binding,
    resolve_voice_previews,
)
from speechnexus_backend.speech.application.voice_drafts import (
    draft_id_for_job,
    voice_input_document,
    voice_input_fits,
    voice_input_shape,
)
from speechnexus_backend.speech.domain.admission import AdmissionRejectedError
from speechnexus_backend.speech.domain.job_admission_readiness import (
    AdmissionReadiness,
    UnclassifiedRefusalError,
)
from speechnexus_backend.speech.domain.job_prerequisites import prerequisite_detail
from speechnexus_backend.speech.domain.public_jobs import (
    CANCELLATION_UNCONFIRMED,
    JOB_KIND_PROFILES,
    JOB_STATES,
    TERMINAL_STATES,
    VOICE_DRAFT_JOB_KINDS,
    VOICE_JOB_DRAFT_KINDS,
    JobArtifactFact,
    JobCancellationReceipt,
    JobCancellationResult,
    JobCreateResult,
    JobEventFact,
    JobIntent,
    JobKind,
    JobProgressFact,
    JobState,
    JobSubmission,
    NewPublicJob,
    PublicJob,
    PublicJobConflictError,
    PublicJobUnavailableError,
    RevisionCreateResult,
    identifier,
)
from speechnexus_backend.speech.domain.publications import (
    Publication,
    PublicationKind,
    PublicationUnavailableError,
)
from speechnexus_backend.speech.infrastructure.admission_sql import admit_in_transaction
from speechnexus_backend.speech.infrastructure.binding_disable_barrier import lock_binding
from speechnexus_backend.speech.infrastructure.canonical_event_read import (
    CanonicalJobEvent,
    read_job_events,
)
from speechnexus_backend.speech.infrastructure.job_cancellation_fence import (
    lock_cancellation_fence,
    write_cancellation_fence,
)
from speechnexus_backend.speech.infrastructure.leases_postgres import (
    _BudgetExpiredError,
    _DeadlineCursor,
)
from speechnexus_backend.speech.infrastructure.leases_sql import LeaseCursor
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    SpeechConnection,
    SpeechPool,
)
from speechnexus_backend.speech.infrastructure.public_job_admission import (
    PublicJobAdmissionRejectedError,
    build_public_job_admission,
    load_admission_readiness,
    rejection_code,
)
from speechnexus_portable_sql.claims import bucket_for, utc_from_epoch_us
from speechnexus_portable_sql.clock import ClockReader, now_us
from speechnexus_portable_sql.psycopg_driver import portable_error
from speechnexus_portable_sql.transaction import is_savepoint_control
from speechnexus_portable_sql.vendor import PoolClosed, PoolTimeout, TooManyRequests, psycopg

_LATEST_PROGRESS = (
    "(SELECT e.progress_{column} FROM speech_job_events AS e "
    "WHERE e.job_id = j.job_id AND e.kind = 'progress' "
    "ORDER BY e.event_seq DESC LIMIT 1) AS latest_progress_{column}"
)
#: 草案事件的投影页。canonical ``job_events`` 只有 ``(event_seq, event_digest, payload_ref)``,
#: 摘要覆盖 ``state``/``occurred_at``/``kind``/``progress_*`` 但**不可逆**(计划 §3.4),所以
#: 这几个列只能来自草案行。canonical 决定的是「哪几条事件存在、顺序如何、身份是什么」;
#: 本语句只负责把它们投影成线路形状。``job_id`` 由调用方校验后绑定,不在这里拼进 SQL。
_DRAFT_EVENT_PAGE = (
    "SELECT event_seq, state, occurred_at_us, kind, progress_unit, "
    "progress_completed, progress_total FROM speech_job_events "
    "WHERE job_id = ? AND event_seq > ? ORDER BY event_seq ASC"
)
_JOB_COLUMNS = (
    "j.job_id, j.workspace_id, j.kind, j.model_id, j.request_digest, j.state, "
    "j.status_version, "
    "j.result_json, j.error_code, j.created_at_us, j.updated_at_us, j.retry_of_job_id, "
    "s.request_id, s.client_reference, s.effective_configuration_json, "
    "s.execution_revision, s.progress_unit, s.progress_total, s.submitted_at_us, "
    + ", ".join(_LATEST_PROGRESS.format(column=column) for column in ("unit", "completed", "total"))
)
_ARTIFACT_COLUMNS = (
    "artifact_id, artifact_kind, artifact_state, media_type, bytes, "
    "sha256, receipt_id, expires_at_us"
)
# The tombstone and catalogue-state tables are named as literals: a table name is an
# identifier, so no dialect can bind it as a parameter, and the interpolation was the only
# thing keeping these statements out of static scope. Every table name below is checked
# against the schema modules' constants by `test_lifecycle_table_literals.py`, so a rename
# or a misspelt literal fails there instead of silently reading the wrong relation.
_PINNED_BINDING_QUERY = (
    "SELECT p.kind, p.object_id, p.revision, p.revision_id, p.published_at_us, "
    "r.definition_json, EXISTS ("
    "SELECT 1 FROM speech_publication_heads AS h "
    "WHERE h.kind = p.kind AND h.object_id = p.object_id "
    "AND h.revision = p.revision AND h.revision_id = p.revision_id) AS is_current, "
    "EXISTS ("
    "SELECT 1 FROM speech_publication_retirements AS retired "
    "WHERE retired.kind = p.kind AND retired.object_id = p.object_id "
    "AND retired.revision = p.revision AND retired.revision_id = p.revision_id) AS is_retired "
    "FROM speech_publications AS p "
    "JOIN speech_binding_revisions AS r ON r.binding_id = p.object_id "
    "AND r.revision = p.revision AND r.revision_id = p.revision_id "
    "WHERE p.kind = 'binding' AND p.object_id = ? AND p.revision = ?"
)


class _Rows(Protocol):
    @property
    def rowcount(self) -> int: ...
    def fetchall(self) -> list[dict[str, Any]]: ...
    def fetchmany(self, size: int) -> list[dict[str, Any]]: ...
    def fetchone(self) -> dict[str, Any] | None: ...


class _Executor(Protocol):
    def execute(self, query: str, parameters: tuple[object, ...] = ()) -> _Rows: ...


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise PublicJobUnavailableError
    return remaining


class _DeadlineRows:
    def __init__(self, raw: _Rows, deadline: float) -> None:
        self.raw, self.deadline = raw, deadline

    @property
    def rowcount(self) -> int:
        _remaining(self.deadline)
        return self.raw.rowcount

    def fetchall(self) -> list[dict[str, Any]]:
        _remaining(self.deadline)
        rows = self.raw.fetchall()
        _remaining(self.deadline)
        return rows

    def fetchmany(self, size: int) -> list[dict[str, Any]]:
        _remaining(self.deadline)
        rows = self.raw.fetchmany(size)
        _remaining(self.deadline)
        return rows

    def fetchone(self) -> dict[str, Any] | None:
        _remaining(self.deadline)
        row = self.raw.fetchone()
        _remaining(self.deadline)
        return row


class _DeadlineConnection:
    def __init__(self, raw: SpeechConnection, deadline: float) -> None:
        self.raw, self.deadline = raw, deadline

    def arm(self) -> None:
        remaining = _remaining(self.deadline)
        self.raw.execute(
            "SELECT set_config('statement_timeout', ?, true)",
            (str(max(1, int(remaining * 1000))),),
        )
        # Control round trips also consume time. Refuse the next SQL/COMMIT
        # if they exhausted it; this is not a hard network/COMMIT interrupter.
        _remaining(self.deadline)

    def execute(self, query: str, parameters: tuple[object, ...] = ()) -> _DeadlineRows:
        if is_savepoint_control(query):
            # 中止事务里唯一还能执行的是保存点控制,`arm()` 的探针会先失败。
            return _DeadlineRows(self.raw.execute(query, parameters), self.deadline)
        self.arm()
        rows = self.raw.execute(query, parameters)
        _remaining(self.deadline)
        return _DeadlineRows(rows, self.deadline)

    def read_only_snapshot(self) -> None:
        """Pin one repeatable-read, read-only snapshot before any query runs.

        ``SET TRANSACTION`` is only legal as a transaction's first statement, so
        this cannot go through ``execute``: ``arm`` writes ``statement_timeout``
        with a query first and would turn the set into an ``ActiveSqlTransaction``.
        The raw round trip is therefore the only one in this transaction without a
        server-side ``statement_timeout``; it scans no table, so the risk is bounded
        to a hung connection, which the deadline checks on both sides and the pool's
        ``connect_timeout`` still bound.
        """
        _remaining(self.deadline)
        self.raw.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        _remaining(self.deadline)

    @contextmanager
    def admission_cursor(self) -> Iterator[_DeadlineCursor]:
        with self.raw.cursor() as raw:
            yield _DeadlineCursor(raw, self.deadline)

    def cursor(self) -> _DeadlineCursor:
        """给 ``keyed_lock.acquire`` 开一条自己的游标:锁语句同样受这笔事务的预算约束.

        ``acquire`` 自己开、自己关游标,所以这里不能用 ``admission_cursor`` 的上下文形态;
        返回的对象与准入路径是同一个 ``_DeadlineCursor``,上限与语句改写都只有一份。
        """

        return _DeadlineCursor(cast(LeaseCursor, self.raw.cursor()), self.deadline)


def _unavailable_detail(error: BaseException) -> str | None:
    """把驱动失败先翻成契约类别,再取公开 detail。

    领域只读 `reason`,不认 psycopg 类型也不读 SQLSTATE;翻译由适配点负责,
    存储这里只负责在抛出自己的拒绝之前先走过那一步。
    """

    return prerequisite_detail(portable_error(error))


class PostgresPublicJobs:
    """Implements the narrow Job facts and store ports with explicit deadlines."""

    def __init__(
        self,
        pool: SpeechPool,
        *,
        admission_pool: SpeechPool | None = None,
        require_admission: bool = False,
        timeout_seconds: float = 3,
        storage_bucket: str = "",
        max_command_bytes: int = 1048576,
        admission_unavailable_detail: str | None = None,
    ) -> None:
        if type(timeout_seconds) not in (int, float) or not 0 < timeout_seconds <= 30:
            raise ValueError("Public Job transactions require bounded deadlines")
        if admission_pool is not None and not 1 <= max_command_bytes <= 8 * 1024 * 1024:
            raise ValueError("Public Job commands require a bounded size")
        self._pool, self._admission_pool, self._timeout = pool, admission_pool, timeout_seconds
        self._require_admission = require_admission or admission_pool is not None
        self._storage_bucket = storage_bucket
        self._max_command_bytes = max_command_bytes
        # A create that cannot reach the admission role used to answer the bare
        # storage-outage code, so "the writer is configured but the admission DSN is
        # blank" read like a database outage. The runtime that left the pool out
        # names the key here; the value never travels (#877 item 1).
        self._admission_unavailable_detail = admission_unavailable_detail

    def now_us(self) -> int:
        return time.time_ns() // 1_000

    def workspace(self, workspace_id: str) -> WorkspaceFact | None:
        rows = self._read(
            "SELECT workspace_state, policy_revision FROM speech_workspaces WHERE workspace_id = ?",
            (identifier(workspace_id),),
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise PublicJobUnavailableError
        return WorkspaceFact(
            int(rows[0]["policy_revision"]), rows[0]["workspace_state"] == "active"
        )

    def latest_binding(self, model_id: str) -> BindingFact | None:
        rows = self._read(
            "SELECT p.kind, p.object_id, p.revision, p.revision_id, p.published_at_us, "
            "r.definition_json FROM speech_publications AS p "
            "JOIN speech_publication_heads AS h "
            "  ON h.kind = p.kind AND h.object_id = p.object_id "
            " AND h.revision = p.revision AND h.revision_id = p.revision_id "
            "JOIN speech_binding_revisions AS r ON r.binding_id = p.object_id "
            "AND r.revision = p.revision AND r.revision_id = p.revision_id "
            "WHERE h.kind = 'binding' AND h.object_id = ? "
            "AND NOT EXISTS ("
            "SELECT 1 FROM speech_publication_retirements AS retired "
            "WHERE retired.kind = 'binding' AND retired.object_id = p.object_id "
            "AND retired.revision = p.revision "
            "AND retired.revision_id = p.revision_id"
            ")",
            (model_id,),
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise PublicJobUnavailableError
        row = rows[0]
        try:
            definition = json.loads(row["definition_json"])
        except json.JSONDecodeError, RecursionError:
            raise PublicJobUnavailableError from None
        if not isinstance(definition, dict):
            raise PublicJobUnavailableError
        return BindingFact(_publication(row), definition)

    def engine_instance_states(self, model_id: str) -> tuple[str, ...]:
        """Name the registered instances serving this model, whatever their state.

        ``engine_instances.binding_revision_id`` is the only durable link from an
        instance to the binding family, so it is the fact that tells "nothing was
        ever registered" apart from "the binding is unpublished" (#877 item 4).
        """
        rows = self._read(
            "SELECT e.instance_state FROM engine_instances AS e "
            "JOIN speech_binding_revisions AS r ON r.revision_id = e.binding_revision_id "
            "WHERE r.binding_id = ? ORDER BY e.instance_state",
            (model_id,),
        )
        return tuple(str(row["instance_state"]) for row in rows)

    def binding_revision(self, binding_id: str, revision: int) -> BindingFact | None:
        return _pinned_binding(self._read(_PINNED_BINDING_QUERY, (binding_id, str(revision))))

    def publication(
        self, kind: PublicationKind, object_id: str, revision: int
    ) -> Publication | None:
        rows = self._read(
            "SELECT kind, object_id, revision, revision_id, published_at_us "
            "FROM speech_publications AS p WHERE kind = ? AND object_id = ? AND revision = ? "
            "AND NOT EXISTS ("
            "SELECT 1 FROM speech_publication_retirements AS retired "
            "WHERE retired.kind = p.kind AND retired.object_id = p.object_id "
            "AND retired.revision = p.revision AND retired.revision_id = p.revision_id"
            ")",
            (kind, object_id, str(revision)),
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise PublicJobUnavailableError
        return _publication(rows[0])

    def pronunciation_exists(self, object_id: str, revision: int) -> bool:
        rows = self._read(
            "SELECT 1 AS present FROM speech_pronunciation_revisions "
            "WHERE pronunciation_id = ? AND revision = ?",
            (object_id, str(revision)),
        )
        return len(rows) == 1

    def asset(self, workspace_id: str, asset_id: str) -> tuple[str, str] | None:
        rows = self._read(
            "SELECT asset_state, purpose FROM speech_assets "
            "WHERE workspace_id = ? AND asset_id = ?",
            (workspace_id, asset_id),
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise PublicJobUnavailableError
        return rows[0]["asset_state"], rows[0]["purpose"]

    def catalog_revision(self) -> int:
        rows = self._read(
            "SELECT revision AS total FROM speech_catalog_state WHERE singleton IS TRUE", ()
        )
        if len(rows) != 1:
            raise PublicJobUnavailableError
        return int(rows[0]["total"])

    def intent_document(self, job_id: str) -> JobIntent | None:
        """Read the canonical public intent; a missing row is never reconstructed.

        ``speech_job_intents`` is authoritative. The legacy copy in
        ``admission_operations`` is deliberately not a fallback: A2 owns that
        column for the complete business command.
        """
        rows = self._read(
            "SELECT j.request_digest AS job_request_digest, "
            "i.request_digest, i.request_document, "
            "(i.job_id IS NOT NULL) AS intent_present "
            "FROM speech_jobs AS j "
            "LEFT JOIN speech_job_intents AS i ON i.job_id = j.job_id "
            "WHERE j.job_id = ?",
            (identifier(job_id),),
        )
        if len(rows) != 1:
            raise PublicJobUnavailableError
        row = rows[0]
        if not row["intent_present"]:
            return None
        if row["request_digest"] != row["job_request_digest"]:
            # A present intent that disagrees with the Job identity is corrupt
            # storage, not content deletion. Never replay it.
            raise PublicJobUnavailableError
        document = row["request_document"]
        if document is None:
            return None
        try:
            return JobIntent(request_digest=row["request_digest"], document=document)
        except ValueError, TypeError, KeyError:
            raise PublicJobUnavailableError from None

    def events(self, job_id: str, *, after_seq: int, limit: int) -> tuple[JobEventFact, ...]:
        """Read one ordered page of persisted events strictly after a sequence.

        **canonical 决定事实集。** ``job_events`` 回答「这个 Job 有哪些事件、顺序如何、身份
        (摘要)是什么」;``speech_job_events`` 里同一 ``(job_id, event_seq)`` 的行只提供
        canonical 没有的投影列(``state``/``occurred_at_us``/``kind``/``progress_*``)。所以
        草案多出来的行不再被发出,canonical 缺投影则视为存储损坏。

        两个例外仍然读草案,理由都是 canonical 按设计不存那条事实:

        * ``event_seq`` 0 的创建事实。它的摘要落在 ``coordination_jobs.initial_event_digest``
          与 outbox 行上,``job_events`` 永远没有它 —— 这也是线路 ``id`` 1 的唯一来源;
        * 一条 canonical 事件都没有的 Job。那是 S1b 之前 ``_mark_running`` 只写草案留下的
          形状,``started_event_gaps`` 会点名它;修好之前草案仍是唯一来源,读路径不该把它变成
          空流。

        两段读在同一笔只读快照里:canonical 与草案由写者在同一笔事务里提交,分开读会让一页
        跨两个快照。页大小仍然不进 SQL(方言没有 ``LIMIT``),多取一行是因为草案比 canonical
        多一条创建事实。
        """

        identity = identifier(job_id)
        deadline = time.monotonic() + self._timeout
        try:
            with self._transaction(deadline) as connection:
                connection.read_only_snapshot()
                canonical = read_job_events(connection, job_id=identity, after_seq=after_seq)
                rows = connection.execute(_DRAFT_EVENT_PAGE, (identity, after_seq)).fetchmany(
                    limit + 1
                )
                if time.monotonic() >= deadline:
                    raise PublicJobUnavailableError
                facts = _project_events(canonical, rows, after_seq=after_seq, limit=limit)
        except (
            psycopg.Error,
            PoolClosed,
            PoolTimeout,
            TooManyRequests,
            ValueError,
            TypeError,
            KeyError,
        ) as error:
            raise PublicJobUnavailableError(_unavailable_detail(error)) from None
        return facts

    def artifact(self, workspace_id: str, artifact_id: str) -> JobArtifactFact | None:
        """Read one committed Artifact row; absence is explicit."""
        rows = self._read(
            "SELECT " + _ARTIFACT_COLUMNS + " FROM speech_artifacts "
            "WHERE workspace_id = ? AND artifact_id = ?",
            (identifier(workspace_id), identifier(artifact_id)),
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise PublicJobUnavailableError
        return _artifact(rows[0])

    def voice_draft_revision(self, draft_id: str, revision: str) -> VoiceDraftRevisionFact | None:
        rows = self._read(
            "SELECT j.workspace_id, r.kind, d.head_revision, r.generation_job_id, "
            "j.state, j.result_json, j.model_id, r.binding_json "
            "FROM speech_voice_draft_revisions AS r "
            "JOIN speech_voice_drafts AS d ON d.draft_id = r.draft_id "
            "JOIN speech_jobs AS j ON j.job_id = r.generation_job_id "
            "WHERE r.draft_id = ? AND r.revision = ?",
            (identifier(draft_id), revision),
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise PublicJobUnavailableError
        row = rows[0]
        try:
            binding = json.loads(row["binding_json"])
            if not isinstance(binding, dict) or set(binding) != {"id", "revision"}:
                raise ValueError
            binding_id, binding_revision = binding["id"], binding["revision"]
            if not isinstance(binding_id, str) or not isinstance(binding_revision, str):
                raise ValueError
            identifier(binding_id)
            if not binding_revision.isdigit() or binding_revision.startswith("0"):
                raise ValueError
            state = row["state"]
            if state not in JOB_STATES:
                raise ValueError
            return VoiceDraftRevisionFact(
                workspace_id=row["workspace_id"],
                kind=row["kind"],
                head_revision=row["head_revision"],
                generation_job_id=row["generation_job_id"],
                state=state,
                result_json=row["result_json"],
                model_id=row["model_id"],
                binding=(binding_id, int(binding_revision)),
            )
        except ValueError, TypeError, KeyError:
            raise PublicJobUnavailableError from None

    def artifacts_batch(
        self, workspace_id: str, artifact_ids: Sequence[str]
    ) -> dict[str, JobArtifactFact]:
        """Read every Artifact a page references in one bounded READ ONLY transaction.

        Missing or non-ready rows stay absent from the mapping; the caller's
        per-Job verification decides whether that absence is fatal.
        """
        wanted = sorted({identifier(artifact_id) for artifact_id in artifact_ids})
        if not wanted:
            return {}
        rows = self._read(
            "SELECT " + _ARTIFACT_COLUMNS + " FROM speech_artifacts "
            "WHERE workspace_id = ? AND artifact_id = ANY(?)",
            (identifier(workspace_id), wanted),
        )
        if len(rows) > len(wanted):
            raise PublicJobUnavailableError
        facts = (_artifact(row) for row in rows)
        return {fact.artifact_id: fact for fact in facts if fact is not None}

    def get(self, job_id: str) -> PublicJob | None:
        rows = self._read(
            "SELECT " + _JOB_COLUMNS + " FROM speech_jobs AS j "
            "LEFT JOIN speech_job_submissions AS s ON s.job_id = j.job_id "
            "WHERE j.job_id = ?",
            (identifier(job_id),),
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise PublicJobUnavailableError
        return _job(rows[0])

    def list_jobs(
        self,
        *,
        workspace_id: str,
        state: str | None,
        kind: str | None,
        after: tuple[int, str] | None,
        limit: int,
    ) -> tuple[PublicJob, ...]:
        # Fetch one lookahead row, never OFFSET or an unbounded in-memory sort.
        if type(limit) is not int or not 1 <= limit <= 101:
            raise ValueError("Invalid Job read bound")
        predicates = ["j.workspace_id = ?"]
        parameters: list[object] = [identifier(workspace_id)]
        if state is not None:
            predicates.append("j.state = ?")
            parameters.append(state)
        if kind is not None:
            predicates.append("j.kind = ?")
            parameters.append(kind)
        if after is not None:
            predicates.append("(j.created_at_us, j.job_id) > (?, ?)")
            parameters.extend(after)
        rows = self._read(
            "SELECT " + _JOB_COLUMNS + " FROM speech_jobs AS j "
            "LEFT JOIN speech_job_submissions AS s ON s.job_id = j.job_id "
            "WHERE " + " AND ".join(predicates) + " ORDER BY j.created_at_us ASC, j.job_id ASC",
            tuple(parameters),
            page_size=limit,
        )
        return tuple(_job(row) for row in rows)

    def cancellation_receipt(self, job_id: str) -> JobCancellationReceipt | None:
        """Read the accepted receipt used by the reconciliation stop adapter."""
        rows = self._read(
            "SELECT " + _CANCELLATION_COLUMNS + " FROM speech_job_cancellations WHERE job_id = ?",
            (identifier(job_id),),
        )
        if len(rows) > 1:
            raise PublicJobUnavailableError
        return _cancellation(rows[0]) if rows else None

    def find_by_key(
        self,
        workspace_id: str,
        key_digest: str,
        request_digest: str,
        retry_of_job_id: str | None,
        *,
        binding_id: str | None,
    ) -> JobCreateResult | None:
        """Read one keyed Job, optionally settling its writer first.

        ``binding_id`` names the lock a writer of this intent holds until it
        commits; a rejection reconciliation passes it so an in-flight original is
        observed instead of reported absent. ``None`` is the best-effort read
        used by the early replay path, which must not wait.
        """
        identifier(workspace_id)
        rows = self._read(
            "SELECT " + _JOB_COLUMNS + " FROM speech_jobs AS j "
            "LEFT JOIN speech_job_submissions AS s ON s.job_id = j.job_id "
            "WHERE j.workspace_id = ? AND j.idempotency_key_digest = ?",
            (workspace_id, key_digest),
            binding_lock=binding_id,
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise PublicJobUnavailableError
        return _replay_digest(rows[0], request_digest, retry_of_job_id)

    def revision_for_job(self, draft_id: str, job_id: str) -> str | None:
        rows = self._read(
            "SELECT revision FROM speech_voice_draft_revisions "
            "WHERE draft_id = ? AND generation_job_id = ?",
            (identifier(draft_id), identifier(job_id)),
        )
        if not rows:
            return None
        if len(rows) != 1:
            raise PublicJobUnavailableError
        return str(rows[0]["revision"])

    @staticmethod
    def _public_code(code: str) -> str:
        """Map an admission refusal, keeping an unmapped code inside the declared envelope.

        ``rejection_code`` raises when an admission code has no public answer. Raising it
        from inside this class's own ``except AdmissionRejectedError`` handler means no
        sibling handler can catch it -- the exception escapes the store, the interface
        layer has no handler for it, and the response becomes a bare 500 ``text/plain``
        instead of the declared ``admission_state_invalid`` envelope. The defect answer
        is therefore produced here, as a refused result the application already maps
        (#828 review F1).
        """
        try:
            return rejection_code(code)
        except PublicJobAdmissionRejectedError:
            return "admission_state_invalid"

    def admission_readiness(self, workspace_id: str) -> AdmissionReadiness:
        """Report one instant by calling the create path's own predicate.

        The read uses the admission role because the same rows admission reads
        must be the ones reported: the Job writer DSN cannot see the reservation
        counters. A store that refuses the read answers the declared storage
        outage instead of a fabricated verdict.
        """
        deadline = time.monotonic() + self._timeout
        try:
            with self._admission_transaction(deadline) as connection:
                # One verdict, one snapshot: the report issues a separate SELECT per
                # fact (workspace, quota, each candidate, its pool and host), and
                # under READ COMMITTED each would see a different committed state --
                # e.g. a create's reservation visible to the slot read but not to the
                # quota read. REPEATABLE READ pins all of them to one instant, and the
                # transaction never writes, so READ ONLY also states that.
                connection.read_only_snapshot()
                now_us = _database_now_us(connection)
                with connection.admission_cursor() as cursor:
                    return load_admission_readiness(cursor, workspace_id, now_us=now_us)
        except (UnclassifiedRefusalError, ValueError) as error:
            # The cause stays chained: an unclassified probe refusal is a defect an
            # operator must be able to read, and the answer is still the declared
            # storage outage rather than a fabricated verdict.
            raise PublicJobUnavailableError from error
        except psycopg.Error:
            raise PublicJobUnavailableError from None

    def create(self, job: NewPublicJob) -> JobCreateResult:
        if self._require_admission and self._admission_pool is None:
            # Reads and cancellations remain available without the admission
            # role; a create that cannot reserve must not write a visible Job.
            return JobCreateResult(
                "rejected",
                error_code="job_unavailable",
                detail=self._admission_unavailable_detail,
            )
        deadline = time.monotonic() + self._timeout
        for attempt in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return JobCreateResult("unknown", error_code="outcome_unknown")
            try:
                transaction = (
                    self._admission_transaction
                    if self._admission_pool is not None
                    else self._transaction
                )
                with transaction(deadline) as connection:
                    # Key replay is decided by the unique constraint on
                    # (workspace_id, idempotency_key_digest); the post-lock lookup
                    # below settles an in-flight writer of the same binding. No
                    # transaction is serialized on the key before that point.
                    if job.idempotency_key_digest is not None:
                        existing = _existing_by_key(connection, job)
                        if existing is not None:
                            return _replay_or_conflict(existing, job)
                    if job.expected_binding is not None:
                        lock_binding(connection, job.expected_binding.object_id)
                        if job.idempotency_key_digest is not None:
                            existing = _existing_by_key(connection, job)
                            if existing is not None:
                                return _replay_or_conflict(existing, job)
                        _validate_pinned_create(connection, job)
                        if job.kind == "voice_validation":
                            rejected = _lock_validation_target(connection, job)
                            if rejected is not None:
                                return JobCreateResult("rejected", error_code=rejected)
                        elif job.kind == "voice_preview":
                            rejected = _lock_preview_target(connection, job)
                            if rejected is not None:
                                return JobCreateResult("rejected", error_code=rejected)
                    else:
                        selected = _binding_is_still_selected(
                            connection,
                            job.kind,
                            job.model_id,
                            job.submission.effective_configuration_json,
                        )
                        if job.idempotency_key_digest is not None:
                            existing = _existing_by_key(connection, job)
                            if existing is not None:
                                return _replay_or_conflict(existing, job)
                        if not selected:
                            return JobCreateResult("rejected", error_code="job_rejected")
                    admitted = False
                    if self._admission_pool is not None:
                        try:
                            with connection.admission_cursor() as cursor:
                                admission = build_public_job_admission(
                                    cursor,
                                    job,
                                    now_us=_database_now_us(connection),
                                    max_command_bytes=self._max_command_bytes,
                                    storage_bucket=self._storage_bucket,
                                )
                                if admission is not None:
                                    result = admit_in_transaction(
                                        cursor,
                                        admission.prepared,
                                        clock=cursor.clock,
                                        max_command_bytes=self._max_command_bytes,
                                        # The same value this create writes into
                                        # speech_jobs.created_at_us below; the coordination
                                        # row is committed first, in the admission cursor.
                                        created_at_us=job.submission.submitted_at_us,
                                    )
                                    if result.outcome != "committed":
                                        return JobCreateResult(
                                            "rejected", error_code="job_unavailable"
                                        )
                                    admitted = True
                        except PublicJobAdmissionRejectedError as error:
                            raise _AdmissionRefusedError(error.code, error.detail) from None
                        except AdmissionRejectedError as error:
                            if error.code == "version_conflict" and attempt == 0:
                                raise _RetryAdmissionError from None
                            raise _AdmissionRefusedError(
                                self._public_code(error.code), error.detail
                            ) from None
                    _insert(connection, job, admitted=admitted)
                    row = _select_job(connection, job.job_id)
                return JobCreateResult("created", _job(row))
            except _AdmissionRefusedError as error:
                return JobCreateResult("rejected", error_code=error.code, detail=error.detail)
            except _RetryAdmissionError:
                # Raised only by attempt 0 after it lost the version race and its
                # transaction rolled back, so retrying cannot duplicate a write.
                # Attempt 1 reports the same condition through ``rejection_code``
                # (``job_admission_contended``) instead of looping; this branch
                # stays as the answer for any future raise site that skips the
                # attempt check.
                if attempt != 0:
                    return JobCreateResult(
                        "rejected", error_code=rejection_code("version_conflict")
                    )
                continue
            except psycopg.errors.UniqueViolation:
                if job.idempotency_key_digest is None:
                    return JobCreateResult("rejected", error_code="job_identity_conflict")
                if attempt == 0:
                    continue
                return JobCreateResult("unknown", error_code="outcome_unknown")
            except PublicJobUnavailableError, psycopg.OperationalError, psycopg.InterfaceError:
                return JobCreateResult("unknown", error_code="outcome_unknown")
            except _BudgetExpiredError:
                # ``admission_cursor`` lends out the leases module's bounded cursor,
                # whose budget refusal has its own type instead of this module's
                # ``PublicJobUnavailableError``. It means the same thing here: the
                # transaction rolled back, so answer "unknown" rather than let the
                # refusal escape as an unhandled exception or call it a rejection.
                return JobCreateResult("unknown", error_code="outcome_unknown")
            except psycopg.errors.QueryCanceled:
                return JobCreateResult("unknown", error_code="outcome_unknown")
            except psycopg.Error as error:
                return JobCreateResult(
                    "rejected",
                    error_code="storage_rejected",
                    detail=_unavailable_detail(error),
                )
        return JobCreateResult("unknown", error_code="outcome_unknown")

    def create_revision(
        self, job: NewPublicJob, *, draft_id: str, expected_revision: str
    ) -> RevisionCreateResult:
        """Append one immutable revision and its Job rows in one transaction.

        Replay is decided before the draft row lock: a head advance must never
        turn a same-key replay into a stale conflict.
        """
        if self._require_admission and self._admission_pool is None:
            return RevisionCreateResult(
                "rejected",
                error_code="job_unavailable",
                detail=self._admission_unavailable_detail,
            )
        deadline = time.monotonic() + self._timeout
        selected: dict[str, Any] | None = None
        revision: str | None = None
        try:
            transaction = (
                self._admission_transaction
                if self._admission_pool is not None
                else self._transaction
            )
            with transaction(deadline) as connection:
                if job.idempotency_key_digest is not None:
                    # The unique constraint on (workspace_id, idempotency_key_digest)
                    # decides this key; the binding lock taken below settles a
                    # concurrent identical append before this lookup is repeated.
                    existing = _existing_by_key(connection, job)
                    if existing is not None:
                        replayed = _replay_digest(existing, job.request_digest, job.retry_of_job_id)
                        if replayed.outcome != "replayed" or replayed.job is None:
                            return RevisionCreateResult(
                                "conflict", error_code="idempotency_conflict"
                            )
                        replayed_revision = _revision_for_job(
                            connection, draft_id, replayed.job.job_id
                        )
                        if replayed_revision is None:
                            return RevisionCreateResult("unknown", error_code="revision_missing")
                        return RevisionCreateResult(
                            "replayed", job=replayed.job, revision=replayed_revision
                        )
                if not _binding_is_still_selected(
                    connection,
                    job.kind,
                    job.model_id,
                    job.submission.effective_configuration_json,
                ):
                    return RevisionCreateResult("rejected", error_code="job_rejected")
                row = connection.execute(
                    "SELECT d.head_revision, d.status, d.kind, d.display_name, "
                    "d.metadata_revision, d.created_at_us, j.workspace_id "
                    "FROM speech_voice_drafts AS d "
                    "JOIN speech_jobs AS j ON j.job_id = d.generation_job_id "
                    "WHERE d.draft_id = ? FOR UPDATE OF d",
                    (draft_id,),
                ).fetchone()
                if row is None or row["workspace_id"] != job.workspace_id:
                    return RevisionCreateResult("not_found")
                draft_kind = VOICE_JOB_DRAFT_KINDS.get(job.kind)
                if draft_kind is None or row["kind"] != draft_kind:
                    return RevisionCreateResult("conflict", error_code="draft_kind_mismatch")
                if row["status"] in ("published", "preview_only"):
                    return RevisionCreateResult("conflict", error_code="draft_not_generatable")
                if row["head_revision"] != expected_revision:
                    return RevisionCreateResult("stale")
                revision = _next_revision(expected_revision)
                if revision is None:
                    return RevisionCreateResult("rejected", error_code="revision_exhausted")
                _, stored_input, binding_json = _voice_stored_values(job, draft_kind)
                _insert_job_rows(connection, job, admitted=False)
                connection.execute(
                    "INSERT INTO speech_voice_draft_revisions "
                    "(draft_id, revision, kind, generation_job_id, input_json, binding_json, "
                    "created_at_us) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        draft_id,
                        revision,
                        draft_kind,
                        job.job_id,
                        stored_input,
                        binding_json,
                        job.submission.submitted_at_us,
                    ),
                )
                # The row is held FOR UPDATE and its head was compared above;
                # repeating head_revision in this predicate is unreachable and
                # must not be mistaken for an independent CAS guard.
                updated = connection.execute(
                    "UPDATE speech_voice_drafts SET head_revision = ?, "
                    "generation_job_id = ?, updated_at_us = GREATEST(updated_at_us, ?) "
                    "WHERE draft_id = ?",
                    (
                        revision,
                        job.job_id,
                        job.submission.submitted_at_us,
                        draft_id,
                    ),
                ).rowcount
                if updated != 1:
                    raise PublicJobUnavailableError
                selected = _select_job(connection, job.job_id)
            if selected is None or revision is None:
                return RevisionCreateResult("unknown", error_code="outcome_unknown")
            return RevisionCreateResult("created", job=_job(selected), revision=revision)
        except psycopg.errors.UniqueViolation:
            return RevisionCreateResult("unknown", error_code="outcome_unknown")
        except (
            PublicJobUnavailableError,
            psycopg.OperationalError,
            psycopg.InterfaceError,
        ):
            return RevisionCreateResult("unknown", error_code="outcome_unknown")
        except psycopg.errors.QueryCanceled:
            return RevisionCreateResult("unknown", error_code="outcome_unknown")
        except psycopg.Error as error:
            # See create(): a deterministic database refusal is not a conflict.
            return RevisionCreateResult(
                "rejected",
                error_code="storage_rejected",
                detail=_unavailable_detail(error),
            )

    def cancel(
        self,
        job_id: str,
        *,
        workspace_id: str | None,
        request_id: str,
        key_digest: str | None,
        request_digest: str,
        now_us: int,
    ) -> JobCancellationResult:
        """Accept one cancellation durably; stop evidence and release stay elsewhere."""
        del now_us  # authoritative time comes from the database clock in this transaction
        identifier(job_id)
        if workspace_id is not None:
            identifier(workspace_id)
        deadline = time.monotonic() + self._timeout
        for attempt in range(2):
            try:
                with self._transaction(deadline) as connection:
                    # Fixed lock order is canonical Job row -> public Job row. The
                    # fence writer must own the canonical row before it touches
                    # `speech_jobs`, because terminal transitions take the same row
                    # first; the gateway takes it too before it reads the fence,
                    # which is what orders acceptance against submit. `job_id` is
                    # the argument, so a caller naming another workspace locks a
                    # row it then refuses to read. Each attempt is its own
                    # transaction, so the retry takes the row again.
                    lock_cancellation_fence(connection, job_id)
                    job_row = _lock_cancel_target(connection, job_id, workspace_id)
                    if job_row is None:
                        return JobCancellationResult("not_found")
                    job = _job(job_row)
                    operation_id, attempt_id = (
                        job_row.get("operation_id"),
                        job_row.get("attempt_id"),
                    )
                    if operation_id is None or attempt_id is None:
                        return JobCancellationResult("unknown")
                    if key_digest is not None:
                        # One cancellation key per workspace is the receipt's unique
                        # constraint; this read answers the settled cases, and a writer that
                        # commits after it loses on the insert below and is re-read by the
                        # retry.
                        key_row = _cancellation_by_key(connection, job.workspace_id, key_digest)
                        if key_row is not None and (
                            key_row["job_id"] != job.job_id
                            or key_row["request_digest"] != request_digest
                        ):
                            return JobCancellationResult("conflict")
                    # A terminal failure whose execution never confirmed stop holds
                    # capacity and must not be reported as a clean cancellation.
                    if job.state == "failed" and job.error_code == CANCELLATION_UNCONFIRMED:
                        return JobCancellationResult("cleanup_pending")
                    receipt_row = _cancellation_by_job(connection, job.job_id)
                    if receipt_row is not None:
                        return JobCancellationResult(
                            "replayed" if _job_is_terminal(job) is False else "terminal",
                            job,
                            _cancellation(receipt_row),
                        )
                    accepted = job.state in ("pending", "running", "cancelling")
                    target = {"pending": "cancelled", "running": "cancelling"}.get(job.state)
                    # Prove "never submitted" here, not later: this transaction holds the
                    # canonical Job row, which is the row a claim CAS-es and the row the
                    # gateway locks before it reads the fence. A claim after this read
                    # blocks until commit and then sees `job_state = 'cancelled'`; a submit
                    # after commit sees the committed fence. So a disposition that is still
                    # `pending` now cannot gain an execution behind us, and the admission
                    # lease is releasable at once instead of waiting for a stop that can
                    # never be observed.
                    never_submitted = (
                        accepted
                        and target == "cancelled"
                        and _never_submitted(connection, job.job_id)
                    )
                    # 整条取消路径共用一个时间点:状态迁移、事件与回执的时戳必须一致.
                    now = _database_now_us(connection)
                    if target is not None:
                        guarded = connection.execute(
                            "UPDATE speech_jobs SET state = ?, "
                            "status_version = status_version + 1, updated_at_us = ? "
                            "WHERE job_id = ? AND status_version = ? AND state = ?",
                            (target, now, job.job_id, job.status_version, job.state),
                        )
                        if guarded.rowcount != 1:
                            raise PublicJobConflictError("Public Job cancellation lost its guard")
                        connection.execute(
                            "INSERT INTO speech_job_events "
                            "(job_id, event_seq, state, occurred_at_us) "
                            "SELECT ?, COALESCE(MAX(event_seq), -1) + 1, ?, ? "
                            "FROM speech_job_events WHERE job_id = ?",
                            (job.job_id, target, now, job.job_id),
                        )
                    requested_at_us = now
                    connection.execute(
                        "INSERT INTO speech_job_cancellations "
                        "(job_id, workspace_id, operation_id, attempt_id, request_id, "
                        "request_digest, idempotency_key_digest, accepted, requested_at_us) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            job.job_id,
                            job.workspace_id,
                            operation_id,
                            attempt_id,
                            request_id,
                            request_digest,
                            key_digest,
                            accepted,
                            requested_at_us,
                        ),
                    )
                    updated = _select_job(connection, job.job_id)
                    inserted = _cancellation_by_job(connection, job.job_id)
                    if accepted:
                        # The canonical Job row is the row the claim reads, so the
                        # accepted cancellation has to close its dispatch disposition
                        # in this same commit: otherwise a pending Job stays claimable
                        # (`job_state = 'pending'`) after its fence is committed, and
                        # every claim of it is skipped on the public state forever.
                        # The public state keeps `cancelling` until a verified stop;
                        # this column is the dispatch disposition, not stop evidence.
                        closed = connection.execute(
                            "UPDATE coordination_jobs SET job_state = 'cancelled' WHERE job_id = ?",
                            (job.job_id,),
                        )
                        if closed.rowcount != 1:
                            raise PublicJobConflictError(
                                "Public Job cancellation lost its dispatch row"
                            )
                        # Last write of acceptance, under the Job row already held:
                        # submit takes the same row lock before it creates an
                        # execution.
                        write_cancellation_fence(
                            connection,
                            job_id=job.job_id,
                            request_id=request_id,
                            accepted_at_us=requested_at_us,
                        )
                    if updated is None or inserted is None:
                        return JobCancellationResult("unknown")
                    current = _job(updated)
                    return JobCancellationResult(
                        "accepted" if accepted else "terminal",
                        current,
                        _cancellation(inserted),
                        never_submitted_operation_id=(operation_id if never_submitted else None),
                    )
            except PublicJobConflictError, PublicJobUnavailableError:
                raise
            except psycopg.errors.UniqueViolation:
                # Only the receipt's (workspace_id, idempotency_key_digest)
                # constraint can name a committed winner here: _lock_cancel_target
                # holds the public Job row FOR UPDATE, so a same-Job duplicate
                # cannot reach this insert, and the fence insert runs under the
                # canonical row lock it re-takes and ignores its own conflict. The
                # winning inserter has therefore committed by the time the index
                # reports the conflict, and one retry reads its receipt and
                # answers the same conflict the removed key lock produced.
                if attempt == 0:
                    continue
                return JobCancellationResult("unknown")
            except psycopg.errors.QueryCanceled, psycopg.OperationalError, psycopg.InterfaceError:
                return JobCancellationResult("unknown")
            except psycopg.Error, PoolClosed, PoolTimeout, TooManyRequests:
                return JobCancellationResult("unknown")
        return JobCancellationResult("unknown")

    def settle_cancelled(
        self, job_id: str, *, expected_version: int, now_us: int
    ) -> PublicJob | None:
        """Close cancelling -> cancelled only after an external verified stop."""
        del now_us
        identifier(job_id)
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("Invalid public Job status version")
        deadline = time.monotonic() + self._timeout
        try:
            with self._transaction(deadline) as connection:
                cancelled_at_us = _database_now_us(connection)
                guarded = connection.execute(
                    "UPDATE speech_jobs SET state = 'cancelled', "
                    "status_version = status_version + 1, updated_at_us = ? "
                    "WHERE job_id = ? AND state = 'cancelling' AND status_version = ?",
                    (cancelled_at_us, job_id, expected_version),
                )
                if guarded.rowcount != 1:
                    return None
                connection.execute(
                    "INSERT INTO speech_job_events "
                    "(job_id, event_seq, state, occurred_at_us) "
                    "SELECT ?, COALESCE(MAX(event_seq), -1) + 1, 'cancelled', ? "
                    "FROM speech_job_events WHERE job_id = ?",
                    (job_id, cancelled_at_us, job_id),
                )
                updated = _select_job(connection, job_id)
            return None if updated is None else _job(updated)
        except (psycopg.Error, PoolClosed, PoolTimeout, TooManyRequests) as error:
            raise PublicJobUnavailableError(_unavailable_detail(error)) from None

    def advance(
        self,
        current: PublicJob,
        target: JobState,
        *,
        result_json: str | None,
        error_code: str | None,
        now_us: int,
    ) -> PublicJob:
        deadline = time.monotonic() + self._timeout
        try:
            with self._transaction(deadline) as connection:
                changed = connection.execute(
                    "UPDATE speech_jobs SET state = ?, status_version = status_version + 1, "
                    "result_json = ?, error_code = ?, updated_at_us = ? "
                    "WHERE job_id = ? AND status_version = ? AND state = ?",
                    (
                        target,
                        result_json,
                        error_code,
                        now_us,
                        current.job_id,
                        current.status_version,
                        current.state,
                    ),
                ).rowcount
                if changed != 1:
                    raise PublicJobConflictError("Public Job version changed")
                # The transition and its persisted event commit together, so a
                # reader never observes a state without its ordered event.
                connection.execute(
                    "INSERT INTO speech_job_events "
                    "(job_id, event_seq, state, occurred_at_us) "
                    "SELECT ?, COALESCE(MAX(event_seq), -1) + 1, ?, ? "
                    "FROM speech_job_events WHERE job_id = ?",
                    (current.job_id, target, now_us, current.job_id),
                )
                row = _select_job(connection, current.job_id)
            return _job(row)
        except PublicJobConflictError, PublicJobUnavailableError:
            raise
        except (psycopg.Error, PoolClosed, PoolTimeout, TooManyRequests) as error:
            raise PublicJobUnavailableError(_unavailable_detail(error)) from None

    def _read(
        self,
        query: str,
        parameters: tuple[object, ...],
        *,
        binding_lock: str | None = None,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]:
        deadline = time.monotonic() + self._timeout
        try:
            with self._transaction(deadline) as connection:
                # A keyed lock is a row lock: PostgreSQL refuses both the lazy bucket
                # INSERT and `SELECT ... FOR UPDATE` in a read-only transaction, so the
                # settling lookup cannot also be read-only. Only the transaction mode is
                # given up -- the statement below is a single SELECT and the role-level
                # authority that used to back this up is unchanged; the one row this
                # transaction may write is the lock's own bucket row.
                if binding_lock is None:
                    connection.execute("SET TRANSACTION READ ONLY")
                else:
                    # Settlement, not exclusion: a same-key writer takes this same
                    # binding lock before it re-checks its key and holds it until
                    # commit, so waiting here makes the lookup observe that writer
                    # instead of reporting absence against an uncommitted row.
                    lock_binding(connection, binding_lock)
                cursor = connection.execute(query, parameters)
                # 页大小不进 SQL:方言没有 `LIMIT`,keyset 谓词已把扫描面收窄。
                rows = cursor.fetchall() if page_size is None else cursor.fetchmany(page_size)
                if time.monotonic() >= deadline:
                    raise PublicJobUnavailableError
            return rows
        except (
            psycopg.Error,
            PoolClosed,
            PoolTimeout,
            TooManyRequests,
            ValueError,
            TypeError,
            KeyError,
            PublicationUnavailableError,
        ) as error:
            raise PublicJobUnavailableError(_unavailable_detail(error)) from None

    @contextmanager
    def _transaction(self, deadline: float) -> Iterator[_DeadlineConnection]:
        with self._connection(self._pool, deadline) as connection:
            yield connection

    @contextmanager
    def _admission_transaction(self, deadline: float) -> Iterator[_DeadlineConnection]:
        if self._admission_pool is None:
            raise PublicJobUnavailableError
        with self._connection(self._admission_pool, deadline) as connection:
            yield connection

    @contextmanager
    def _connection(self, pool: SpeechPool, deadline: float) -> Iterator[_DeadlineConnection]:
        committing = False
        try:
            with pool.connection(timeout=_remaining(deadline)) as raw:
                connection = _DeadlineConnection(raw, deadline)
                _remaining(deadline)
                yield connection
                connection.arm()
                committing = True
            _remaining(deadline)
        except psycopg.Error as error:
            if committing:
                raise PublicJobUnavailableError(_unavailable_detail(error)) from None
            raise


class _AdmissionRefusedError(Exception):
    """Exit the transaction so no partial reservation can commit."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code = code
        self.detail = detail


class _RetryAdmissionError(Exception):
    """A version race rolled the whole transaction back; retry it once."""


def _database_now_us(connection: _Executor) -> int:
    """公开 Job 的「现在」:交给便携时钟读,失败仍按本模块的错误语义上报."""

    try:
        return now_us(cast(ClockReader, connection))
    except (LookupError, TypeError) as error:
        raise PublicJobUnavailableError from error


_CANCELLATION_COLUMNS = (
    "job_id, workspace_id, operation_id, attempt_id, request_id, request_digest, "
    "idempotency_key_digest, accepted, requested_at_us"
)


def _never_submitted(connection: _Executor, job_id: str) -> bool:
    """Whether this Job never left the queue, read under the canonical Job row lock.

    ``coordination_jobs.job_state = 'pending'`` is the whole proof: the claim is the
    only writer that leaves it (``claimed``), and every later step -- marking the Job
    running, writing the submit intent, submitting -- happens after that commit. So a
    pending disposition means no claim was ever committed, no intent exists, and no
    execution can exist to stop.

    The caller holds that row, which is also the row a claim CAS-es and the row the
    gateway locks before it reads the cancellation fence: a claim arriving after this
    read blocks until commit and then fails its ``job_state = 'pending'`` predicate,
    and a submit arriving after commit sees the committed fence. Neither can invalidate
    the answer.

    The caller only asks this for a Job the public projection still calls ``pending``
    (the acceptance that is about to write ``cancelled``), so a Job that dispatches
    already moved out of both the public pending state and the pending disposition.

    Deliberately not read: ``submit_intents``. The Job writer's grant set is narrower
    than the dispatcher's, and a proof that needs a new privilege on the cancel path
    would fail closed as a 500 in a deployment that did not re-provision. The release
    predicate re-reads the intents under the lease lock anyway.
    """
    dispatch = connection.execute(
        "SELECT job_state FROM coordination_jobs WHERE job_id = ?", (job_id,)
    ).fetchone()
    return dispatch is not None and dispatch["job_state"] == "pending"


def _lock_cancel_target(
    connection: _Executor, job_id: str, workspace_id: str | None
) -> dict[str, Any] | None:
    query = (
        "SELECT " + _JOB_COLUMNS + ", c.operation_id, c.attempt_id "
        "FROM speech_jobs AS j "
        "LEFT JOIN speech_job_submissions AS s ON s.job_id = j.job_id "
        "LEFT JOIN coordination_jobs AS c ON c.job_id = j.job_id "
        "WHERE j.job_id = ?"
    )
    parameters: tuple[object, ...] = (job_id,)
    if workspace_id is not None:
        query += " AND j.workspace_id = ?"
        parameters += (workspace_id,)
    query += " FOR UPDATE OF j"
    rows = connection.execute(query, parameters).fetchall()
    if len(rows) > 1:
        raise PublicJobUnavailableError
    return rows[0] if rows else None


def _cancellation_by_key(
    connection: _Executor, workspace_id: str, key_digest: str
) -> dict[str, Any] | None:
    rows = connection.execute(
        "SELECT " + _CANCELLATION_COLUMNS + " FROM speech_job_cancellations "
        "WHERE workspace_id = ? AND idempotency_key_digest = ?",
        (workspace_id, key_digest),
    ).fetchall()
    if len(rows) > 1:
        raise PublicJobUnavailableError
    return rows[0] if rows else None


def _cancellation_by_job(connection: _Executor, job_id: str) -> dict[str, Any] | None:
    rows = connection.execute(
        "SELECT " + _CANCELLATION_COLUMNS + " FROM speech_job_cancellations WHERE job_id = ?",
        (job_id,),
    ).fetchall()
    if len(rows) > 1:
        raise PublicJobUnavailableError
    return rows[0] if rows else None


def _cancellation(row: dict[str, Any]) -> JobCancellationReceipt:
    try:
        return JobCancellationReceipt(
            job_id=row["job_id"],
            workspace_id=row["workspace_id"],
            operation_id=row["operation_id"],
            attempt_id=row["attempt_id"],
            request_id=row["request_id"],
            request_digest=row["request_digest"],
            idempotency_key_digest=row["idempotency_key_digest"],
            accepted=row["accepted"],
            requested_at_us=int(row["requested_at_us"]),
        )
    except KeyError, TypeError, ValueError:
        raise PublicJobUnavailableError from None


def _job_is_terminal(job: PublicJob) -> bool:
    return job.state in TERMINAL_STATES


def _binding_is_still_selected(
    connection: _Executor, kind: JobKind, model_id: str, configuration_json: str
) -> bool:
    """Serialize a new Job write with lifecycle selection changes."""
    try:
        configuration = json.loads(configuration_json)
        reference = configuration["models"][JOB_KIND_PROFILES[kind].model_slot]
        if (
            not isinstance(reference, dict)
            or reference.get("id") != model_id
            or not isinstance(reference.get("revision"), str)
        ):
            return False
        revision = reference["revision"]
    except ValueError, TypeError, KeyError, RecursionError:
        return False
    lock_binding(connection, model_id)
    row = connection.execute(
        "SELECT h.revision FROM speech_publication_heads h "
        "JOIN speech_publications p ON p.kind=h.kind AND p.object_id=h.object_id "
        "AND p.revision=h.revision AND p.revision_id=h.revision_id "
        "WHERE h.kind='binding' AND h.object_id=? AND NOT EXISTS ("
        "SELECT 1 FROM speech_publication_retirements r "
        "WHERE r.kind=h.kind AND r.object_id=h.object_id "
        "AND r.revision=h.revision AND r.revision_id=h.revision_id)",
        (model_id,),
    ).fetchone()
    return row is not None and row["revision"] == revision


def _publication(row: dict[str, Any]) -> Publication:
    try:
        return Publication(
            kind=row["kind"],
            object_id=row["object_id"],
            revision=int(row["revision"]),
            revision_id=row["revision_id"],
            published_at_us=int(row["published_at_us"]),
        )
    except ValueError, TypeError, KeyError:
        raise PublicJobUnavailableError from None


def _pinned_binding(rows: list[dict[str, Any]]) -> BindingFact | None:
    if not rows:
        return None
    if len(rows) != 1:
        raise PublicJobUnavailableError
    row = rows[0]
    try:
        definition = json.loads(row["definition_json"])
        if (
            not isinstance(definition, dict)
            or type(row["is_current"]) is not bool
            or type(row["is_retired"]) is not bool
        ):
            raise PublicJobUnavailableError
        return BindingFact(_publication(row), definition, row["is_current"], row["is_retired"])
    except ValueError, TypeError, KeyError, RecursionError:
        raise PublicJobUnavailableError from None


def _locked_artifact_reader(
    connection: _Executor,
) -> Callable[[str, str], JobArtifactFact | None]:
    """Read one Artifact through this transaction instead of the request facts."""

    def read(workspace_id: str, artifact_id: str) -> JobArtifactFact | None:
        row = connection.execute(
            "SELECT " + _ARTIFACT_COLUMNS + " FROM speech_artifacts "
            "WHERE workspace_id = ? AND artifact_id = ?",
            (workspace_id, artifact_id),
        ).fetchone()
        return None if row is None else _artifact(row)

    return read


def _lock_validation_target(connection: _Executor, job: NewPublicJob) -> str | None:
    """Recheck the candidate under the draft row lock before the Job insert.

    ``_prepare_job`` resolves the candidate in earlier statements. Holding the
    draft row here prevents a concurrent append from advancing the head, but it
    does not refresh what those earlier statements already read. The locked
    statement therefore re-reads every fact this transaction can see: the head,
    the draft lifecycle status, the generation Job state and result, and every
    preview Artifact that result references. Preview readiness reuses
    ``resolve_voice_previews``, the same rule the prepare step and the public
    projections apply, so a preview that turns non-ready between prepare and
    insert is rejected instead of being admitted with stale evidence.

    Binding publication is not re-read under this lock on purpose.
    ``_validate_pinned_create`` already re-reads the pinned revision in this
    same transaction while holding ``lock_binding`` until commit, and
    ``create_revision`` takes that binding advisory lock before the draft row
    lock. Re-reading it here would acquire the binding lock after this row lock
    and invert the established binding -> draft order.

    The draft row lock does not cover the Artifact row itself, so an expiry
    committed after this statement is outside its scope. This re-read closes the
    prepare -> insert gap; it does not make Artifact state immutable.
    """
    try:
        intent = json.loads(job.request_document)
        request_input = intent["input"]
        draft_id, revision = request_input["voice_draft_id"], request_input["draft_revision"]
    except ValueError, TypeError, KeyError:
        raise PublicJobUnavailableError from None
    row = connection.execute(
        "SELECT d.head_revision, d.status, r.kind AS draft_kind, "
        "j.state AS generation_state, j.result_json AS generation_result, "
        "j.workspace_id AS generation_workspace "
        "FROM speech_voice_drafts AS d "
        "JOIN speech_voice_draft_revisions AS r "
        "ON r.draft_id = d.draft_id AND r.revision = ? "
        "JOIN speech_jobs AS j ON j.job_id = r.generation_job_id "
        "WHERE d.draft_id = ? FOR UPDATE OF d",
        (revision, draft_id),
    ).fetchone()
    if row is None or row["generation_workspace"] != job.workspace_id:
        return "not_found"
    if row["head_revision"] != revision:
        return "stale"
    if row["status"] in ("published", "preview_only"):
        return "draft_not_generatable"
    if row["generation_state"] != "succeeded":
        return "not_candidate"
    draft_job_kind = VOICE_DRAFT_JOB_KINDS.get(row["draft_kind"])
    if draft_job_kind is None:
        # The revision's stored draft kind is outside the vocabulary. The CHECK
        # constraint is the last line, not the only one: a history without it
        # must answer storage-unavailable like the application's validation
        # guard, not raise KeyError into a 500.
        return "job_unavailable"
    try:
        resolve_voice_previews(
            workspace_id=job.workspace_id,
            kind=draft_job_kind,
            state=row["generation_state"],
            result_json=row["generation_result"],
            artifact=_locked_artifact_reader(connection),
        )
    except PublicJobUnavailableError:
        # A result or Artifact that no longer resolves is not a validation
        # target. The prepare step reports the same condition as unavailable.
        return "job_rejected"
    return None


def _lock_preview_target(connection: _Executor, job: NewPublicJob) -> str | None:
    """Recheck the exact head candidate under the draft row lock before insert.

    The early replay lookup runs before this lock. A concurrent-commit miss is
    retried by ``PublicJobs.submit`` only after this transaction fails, i.e.
    after any lock it took has been released, so a head advance never turns a
    same-key replay into a stale conflict.
    """
    try:
        intent = json.loads(job.request_document)
        request_input = intent["input"]
        draft_id, revision = request_input["voice_draft_id"], request_input["draft_revision"]
    except ValueError, TypeError, KeyError:
        raise PublicJobUnavailableError from None
    row = connection.execute(
        "SELECT d.head_revision, j.state AS generation_state, "
        "j.workspace_id AS generation_workspace "
        "FROM speech_voice_drafts AS d "
        "JOIN speech_voice_draft_revisions AS r "
        "ON r.draft_id = d.draft_id AND r.revision = ? "
        "JOIN speech_jobs AS j ON j.job_id = r.generation_job_id "
        "WHERE d.draft_id = ? FOR UPDATE OF d",
        (revision, draft_id),
    ).fetchone()
    if row is None or row["generation_workspace"] != job.workspace_id:
        return "not_found"
    if row["head_revision"] != revision:
        return "stale"
    if row["generation_state"] != "succeeded":
        return "not_candidate"
    return None


def _validate_pinned_create(connection: _Executor, job: NewPublicJob) -> None:
    expected = job.expected_binding
    if expected is None:
        raise ModelBindingError("model_binding_not_published")
    reference = (expected.object_id, expected.revision)
    intent = json.loads(job.request_document)
    profile = JOB_KIND_PROFILES[job.kind]
    if not profile.pinned:
        # A kind that cannot carry a pin never reaches this function: the
        # contract, ``_prepare_job`` and ``NewPublicJob`` each refuse the shape
        # first (#1040). Keep the closed failure rather than answering a request
        # error for a fact that no caller can produce.
        raise PublicJobUnavailableError
    task = profile.task
    if task is None:
        # Only a preview has no task of its own: it runs on the draft kind's
        # task, still under the pinned binding.
        request_input = intent.get("input")
        if not isinstance(request_input, dict) or not isinstance(
            request_input.get("voice_draft_id"), str
        ):
            raise ModelBindingError("model_binding_not_current")
        row = connection.execute(
            "SELECT kind FROM speech_voice_drafts WHERE draft_id = ?",
            (request_input["voice_draft_id"],),
        ).fetchone()
        if row is None:
            raise ModelBindingError("model_binding_not_current")
        task = VOICE_DRAFT_JOB_KINDS.get(row["kind"])
        if task is None:
            # Same store-consistency class as the missing row above: the
            # target's stored kind is outside the vocabulary, so the pinned
            # binding is no longer resolvable. A schema without the CHECK
            # must answer a request-shape refusal, not a KeyError.
            raise ModelBindingError("model_binding_not_current")
    binding = require_pinned_binding(
        _pinned_binding(
            connection.execute(_PINNED_BINDING_QUERY, (reference[0], str(reference[1]))).fetchall()
        ),
        reference,
        job.model_id,
        task=task,
    )
    if binding.publication != expected:
        raise ModelBindingError("model_binding_not_current")
    configuration = json.loads(job.submission.effective_configuration_json)
    if (
        intent.get("kind") != job.kind
        or intent.get("model", job.model_id) != job.model_id
        or intent.get("model_binding") != expected.reference
        or configuration.get("models", {}).get(profile.model_slot) != expected.reference
    ):
        raise ModelBindingError("model_binding_mismatch")


def _progress(row: dict[str, Any]) -> JobProgressFact | None:
    """The committed progress value in one row, or None for a lifecycle row."""
    if row["kind"] == "lifecycle":
        return None
    if row["progress_unit"] is None or row["progress_completed"] is None:
        raise ValueError("Progress row is missing its fact")
    return JobProgressFact(
        unit=row["progress_unit"],
        completed=int(row["progress_completed"]),
        total=None if row["progress_total"] is None else int(row["progress_total"]),
    )


def _event_fact(row: dict[str, Any]) -> JobEventFact:
    """One draft projection row as the declared event fact."""

    return JobEventFact(
        event_seq=int(row["event_seq"]),
        state=row["state"],
        occurred_at_us=int(row["occurred_at_us"]),
        kind=row["kind"],
        progress=_progress(row),
    )


def _project_events(
    canonical: tuple[CanonicalJobEvent, ...],
    rows: list[dict[str, Any]],
    *,
    after_seq: int,
    limit: int,
) -> tuple[JobEventFact, ...]:
    """Combine the canonical fact set with the draft projection rows of one page.

    Membership and order come from ``canonical``; ``rows`` only supplies the columns
    canonical does not store. The two shapes that stay draft-sourced are named in
    ``PostgresPublicJobs.events``: the creation fact at ``event_seq`` 0 and a Job
    with no canonical event at all.
    """

    if not canonical:
        # 没有 canonical 事件的 Job(S1b 之前的形状):草案仍是唯一来源。发出全部草案行
        # 而不是空流 —— 否则一次数据缺口会以「这个 Job 从没发生过任何事」的样子出现。
        return tuple(_event_fact(row) for row in rows[:limit])
    projection = {int(row["event_seq"]): row for row in rows}
    facts: list[JobEventFact] = []
    # 创建事实:canonical 按设计没有 ``event_seq`` 0,而线路 ``id`` 1 只能由它产生。
    creation = projection.get(0) if after_seq < 0 else None
    if creation is not None:
        facts.append(_event_fact(creation))
    for event in canonical[:limit]:
        row = projection.get(event.event_seq)
        if row is None:
            # canonical 说这条事实存在,草案却没有它的投影:不是「少一帧」,是两处不一致。
            raise PublicJobUnavailableError
        facts.append(_event_fact(row))
    return tuple(facts)


def _artifact(row: dict[str, Any]) -> JobArtifactFact | None:
    """A ready Artifact with a committed receipt; anything else has no fact."""
    if row["artifact_state"] != "ready" or row["receipt_id"] is None:
        return None
    try:
        return JobArtifactFact(
            artifact_id=row["artifact_id"],
            kind=row["artifact_kind"],
            media_type=row["media_type"],
            bytes=int(row["bytes"]),
            sha256=row["sha256"],
            receipt_id=row["receipt_id"],
            expires_at_us=(None if row["expires_at_us"] is None else int(row["expires_at_us"])),
        )
    except ValueError, TypeError, KeyError:
        raise PublicJobUnavailableError from None


def _job(row: dict[str, Any] | None) -> PublicJob:
    if row is None or row.get("request_id") is None:
        raise PublicJobUnavailableError
    try:
        submission = JobSubmission(
            request_id=row["request_id"],
            client_reference=row["client_reference"],
            effective_configuration_json=row["effective_configuration_json"],
            execution_revision=int(row["execution_revision"]),
            progress_unit=row["progress_unit"],
            progress_total=row["progress_total"],
            submitted_at_us=int(row["submitted_at_us"]),
        )
        return PublicJob(
            job_id=row["job_id"],
            workspace_id=row["workspace_id"],
            kind=row["kind"],
            model_id=row["model_id"],
            state=row["state"],
            status_version=int(row["status_version"]),
            result_json=row["result_json"],
            error_code=row["error_code"],
            created_at_us=int(row["created_at_us"]),
            updated_at_us=int(row["updated_at_us"]),
            submission=submission,
            retry_of_job_id=row.get("retry_of_job_id"),
            progress=(
                None
                if row.get("latest_progress_unit") is None
                else JobProgressFact(
                    unit=row["latest_progress_unit"],
                    completed=int(row["latest_progress_completed"]),
                    total=(
                        None
                        if row.get("latest_progress_total") is None
                        else int(row["latest_progress_total"])
                    ),
                )
            ),
        )
    except ValueError, TypeError, KeyError:
        raise PublicJobUnavailableError from None


def _select_job(connection: _Executor, job_id: str) -> dict[str, Any] | None:
    rows = connection.execute(
        "SELECT " + _JOB_COLUMNS + " FROM speech_jobs AS j "
        "LEFT JOIN speech_job_submissions AS s ON s.job_id = j.job_id "
        "WHERE j.job_id = ?",
        (job_id,),
    ).fetchall()
    if len(rows) > 1:
        raise psycopg.errors.InternalError("Public Job identity is not unique")
    return rows[0] if rows else None


def _existing_by_key(connection: _Executor, job: NewPublicJob) -> dict[str, Any] | None:
    rows = connection.execute(
        "SELECT " + _JOB_COLUMNS + " FROM speech_jobs AS j "
        "LEFT JOIN speech_job_submissions AS s ON s.job_id = j.job_id "
        "WHERE j.workspace_id = ? AND j.idempotency_key_digest = ?",
        (job.workspace_id, job.idempotency_key_digest),
    ).fetchall()
    if len(rows) > 1:
        raise psycopg.errors.InternalError("Idempotency identity is not unique")
    return rows[0] if rows else None


def _replay_or_conflict(row: dict[str, Any], job: NewPublicJob) -> JobCreateResult:
    return _replay_digest(row, job.request_digest, job.retry_of_job_id)


def _replay_digest(
    row: dict[str, Any], request_digest: str, retry_of_job_id: str | None
) -> JobCreateResult:
    """One key identifies one intent and one operation; lineage is part of it."""
    if row.get("request_digest") != request_digest or row.get("retry_of_job_id") != retry_of_job_id:
        return JobCreateResult("conflict", error_code="idempotency_conflict")
    return JobCreateResult("replayed", _job(row))


def _insert_job_rows(connection: _Executor, job: NewPublicJob, *, admitted: bool) -> None:
    submission = job.submission
    attempt_id = job.job_id + "-a1"
    connection.execute(
        "INSERT INTO speech_jobs "
        "(job_id, workspace_id, kind, model_id, request_digest, idempotency_key_digest, "
        "retry_of_job_id, state, status_version, result_json, error_code, "
        "created_at_us, updated_at_us) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 1, NULL, NULL, ?, ?)",
        (
            job.job_id,
            job.workspace_id,
            job.kind,
            job.model_id,
            job.request_digest,
            job.idempotency_key_digest,
            job.retry_of_job_id,
            submission.submitted_at_us,
            submission.submitted_at_us,
        ),
    )
    connection.execute(
        "INSERT INTO speech_job_events (job_id, event_seq, state, occurred_at_us) "
        "VALUES (?, 0, 'pending', ?)",
        (job.job_id, submission.submitted_at_us),
    )
    connection.execute(
        "INSERT INTO speech_job_submissions "
        "(job_id, request_id, client_reference, effective_configuration_json, "
        "execution_revision, progress_unit, progress_total, submitted_at_us) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            job.job_id,
            submission.request_id,
            submission.client_reference,
            submission.effective_configuration_json,
            str(submission.execution_revision),
            submission.progress_unit,
            submission.progress_total,
            submission.submitted_at_us,
        ),
    )
    if not admitted:
        # The assembly created this Job without an admission pool, so nothing
        # reserved it: this anchor is the identity the dispatch queue's legacy
        # mode claims. It is not an execution command -- the production claim
        # joins attempts and leases this branch never writes. No public entry
        # point creates such a kind: submission refuses it before the store is
        # called (#1080). A direct store caller still can, which is why this
        # branch stays -- it is the writer plan A's recipe sandbox resolves.
        connection.execute(
            "INSERT INTO admission_operations "
            "(operation_id, workspace_id, request_digest, request_document, "
            "initial_attempt_id, current_attempt_id, recorded_at_us) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                job.job_id,
                job.workspace_id,
                job.request_digest,
                job.request_document,
                attempt_id,
                attempt_id,
                max(1, submission.submitted_at_us),
            ),
        )
    # The public intent also has its own authoritative row. No ON CONFLICT:
    # a second intent for one Job must abort the create, not be ignored.
    connection.execute(
        "INSERT INTO speech_job_intents "
        "(job_id, request_digest, request_document, recorded_at_us) "
        "VALUES (?, ?, ?, ?)",
        (
            job.job_id,
            job.request_digest,
            job.request_document,
            max(1, submission.submitted_at_us),
        ),
    )
    if not admitted:
        # Admission owns the coordination claim/outbox when it runs. Without it,
        # the create still writes the claim row the legacy claim mode selects.
        connection.execute(
            "INSERT INTO coordination_jobs "
            "(job_id, operation_id, attempt_id, initial_event_id, initial_event_digest, "
            "request_digest, bucket_no, due_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job.job_id,
                job.job_id,
                attempt_id,
                job.job_id + "-queued",
                job.initial_event_digest,
                job.request_digest,
                int(bucket_for(job.job_id)),
                # canonical_source_map.json freezes due_at's source at
                # speech_jobs.created_at_us, which the insert above writes from this
                # same local. Non-positive stays NULL, exactly as 0065 leaves it.
                utc_from_epoch_us(submission.submitted_at_us, field="submitted_at_us"),
            ),
        )
        connection.execute(
            "INSERT INTO coordination_outbox (event_id, job_id, event_digest) VALUES (?, ?, ?)",
            (job.job_id + "-queued", job.job_id, job.initial_event_digest),
        )


def _voice_stored_values(job: NewPublicJob, voice_kind: str) -> tuple[dict[str, Any], str, str]:
    """Canonical stored input and pinned voice binding for one revision row."""
    try:
        intent = json.loads(job.request_document)
        if not isinstance(intent, dict) or not isinstance(intent.get("input"), dict):
            raise ValueError
        source = intent["input"]
        voice_input = voice_input_shape(source, voice_kind)
        stored_input = voice_input_document(source, voice_kind)
        if not voice_input_fits(stored_input):
            raise ValueError
        configuration = json.loads(job.submission.effective_configuration_json)
        binding = configuration.get("models", {}).get("voice")
        if not isinstance(binding, dict) or set(binding) != {"id", "revision"}:
            raise ValueError
        return (
            voice_input,
            stored_input,
            json.dumps(binding, ensure_ascii=False),
        )
    except ValueError, TypeError, KeyError, RecursionError:
        raise PublicJobUnavailableError from None


def _next_revision(current: str) -> str | None:
    try:
        value = int(current) + 1
    except ValueError:
        return None
    if value >= 10**19:
        return None
    return str(value)


def _revision_for_job(connection: _Executor, draft_id: str, job_id: str) -> str | None:
    rows = connection.execute(
        "SELECT revision FROM speech_voice_draft_revisions "
        "WHERE draft_id = ? AND generation_job_id = ?",
        (draft_id, job_id),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise PublicJobUnavailableError
    return str(rows[0]["revision"])


def _insert_creation_draft(connection: _Executor, job: NewPublicJob) -> None:
    submission = job.submission
    voice_kind = job.kind.removeprefix("voice_")
    voice_input, stored_input, binding_json = _voice_stored_values(job, voice_kind)
    connection.execute(
        "INSERT INTO speech_voice_drafts "
        "(draft_id, generation_job_id, kind, status, head_revision, metadata_revision, "
        "display_name, input_json, binding_json, created_at_us, updated_at_us) "
        "VALUES (?,?,?,'generating','1',1,?,?,?,?,?)",
        (
            draft_id_for_job(job.job_id),
            job.job_id,
            voice_kind,
            voice_input.get("display_name", "Voice " + voice_kind),
            stored_input,
            binding_json,
            submission.submitted_at_us,
            submission.submitted_at_us,
        ),
    )
    connection.execute(
        "INSERT INTO speech_voice_draft_revisions "
        "(draft_id, revision, kind, generation_job_id, input_json, binding_json, "
        "created_at_us) VALUES (?,'1',?,?,?,?,?)",
        (
            draft_id_for_job(job.job_id),
            voice_kind,
            job.job_id,
            stored_input,
            binding_json,
            submission.submitted_at_us,
        ),
    )


def _insert(connection: _Executor, job: NewPublicJob, *, admitted: bool) -> None:
    _insert_job_rows(connection, job, admitted=admitted)
    if job.kind in ("voice_design", "voice_clone"):
        _insert_creation_draft(connection, job)
