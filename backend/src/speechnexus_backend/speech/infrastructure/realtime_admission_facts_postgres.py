"""Read live realtime admission facts on the session transaction's cursor."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from speechnexus_backend.speech.application.effective_configuration import revision_text
from speechnexus_backend.speech.domain.admission import AdmissionRejectedError, AdmitRecipe
from speechnexus_backend.speech.domain.owners import OwnerAuthority, OwnerRejectedError
from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeSession,
    SessionPlan,
    SessionRejectedError,
    SessionUnavailableError,
)
from speechnexus_backend.speech.domain.runtime_intents import integer
from speechnexus_backend.speech.infrastructure.admission_recovery_sql import AdmissionCursor, one
from speechnexus_backend.speech.infrastructure.admission_sql import _quota
from speechnexus_backend.speech.infrastructure.catalog_keyed_lock import lock_voice
from speechnexus_backend.speech.infrastructure.owners_sql import read_ownership
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    ApprovedRealtimeDuplexRecipe,
    ApprovedRealtimeRecipe,
    RealtimeAdmissionFacts,
    RealtimeInstanceFact,
    RealtimeRecipe,
    matches_realtime_recipe,
    prepare_realtime_admission,
    realtime_component_plan,
)
from speechnexus_backend.speech.infrastructure.realtime_session_policy import (
    _workspace_policy_revision,
)
from speechnexus_backend.speech.infrastructure.realtime_voice_facts_postgres import (
    read_realtime_instance,
    require_realtime_voice,
)
from speechnexus_portable_sql.clock import ClockReader, now_us
from speechnexus_portable_sql.realtime_fence import QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX

type RequireRealtimeVoice = Callable[
    [AdmissionCursor, ApprovedRealtimeRecipe, SessionPlan, RealtimeInstanceFact], int
]


class PostgresRealtimeAdmissionPlanner:
    """Use explicit deployment approvals and the caller's admission transaction."""

    def __init__(self, recipes: tuple[RealtimeRecipe, ...], *, max_command_bytes: int) -> None:
        integer(max_command_bytes, minimum=1)
        self._recipes = recipes
        self._max_command_bytes = max_command_bytes

    def __call__(
        self, cursor: AdmissionCursor, session: RealtimeSession, connection_id: str
    ) -> AdmitRecipe:
        return self._prepare(cursor, session, connection_id, require_realtime_voice)

    def prepare_probe(
        self,
        cursor: AdmissionCursor,
        session: RealtimeSession,
        connection_id: str,
        *,
        require_voice: RequireRealtimeVoice,
    ) -> AdmitRecipe:
        """Use the independently verified voice deadline of a private TTS probe."""
        if not session.deployment_id.startswith(QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX):
            raise AdmissionRejectedError("policy_or_resource_disabled")
        if not session.plan.supports_public_tts:
            raise AdmissionRejectedError("recipe_mismatch")
        return self._prepare(cursor, session, connection_id, require_voice)

    def _prepare(
        self,
        cursor: AdmissionCursor,
        session: RealtimeSession,
        connection_id: str,
        require_voice: RequireRealtimeVoice,
    ) -> AdmitRecipe:
        matches = tuple(
            recipe for recipe in self._recipes if matches_realtime_recipe(session, recipe)
        )
        if len(matches) != 1:
            raise AdmissionRejectedError("recipe_mismatch")
        recipe = matches[0]
        live = _read_facts(cursor, recipe, session, require_voice=require_voice)
        return prepare_realtime_admission(
            session=session,
            connection_id=connection_id,
            approved=recipe,
            live=live,
            max_command_bytes=self._max_command_bytes,
        )


def _read_facts(
    cursor: AdmissionCursor,
    recipe: RealtimeRecipe,
    session: RealtimeSession,
    *,
    require_voice: RequireRealtimeVoice,
) -> RealtimeAdmissionFacts:
    workspace_id = recipe.workspace_id
    tts = recipe.tts if isinstance(recipe, ApprovedRealtimeDuplexRecipe) else recipe
    if tts.tts is not None:
        # Take the catalogue lock shared with voice publication, retirement and
        # source revocation before checking capacity or writing the new lease.
        lock_voice(cursor, tts.tts.voice_id)
    # The caller already holds the binding key and session row. Workspace edits
    # lock this catalogue row without taking resource locks. Taking the same lock
    # blocks a concurrent disable before shared admission takes the resource locks.
    one(
        cursor,
        "SELECT workspace_id FROM speech_workspaces WHERE workspace_id = ? FOR UPDATE",
        (workspace_id,),
    )
    try:
        workspace_revision = revision_text(_workspace_policy_revision(cursor, workspace_id))
        if workspace_revision != recipe.workspace_policy_revision:
            raise AdmissionRejectedError("policy_or_resource_disabled")
        quota = _quota(
            one(cursor, "SELECT * FROM workspace_quotas WHERE workspace_id = ?", (workspace_id,))
        )
        pools = sorted({stage.runtime_plan.binding.pool_id for stage in recipe.approved.stages})
        authorities = tuple(_authority(cursor, pool_id) for pool_id in pools)
        instance_ids = sorted({pin.instance_id for pin in recipe.stage_pins})
        instances = tuple(
            read_realtime_instance(cursor, instance_id) for instance_id in instance_ids
        )
        voice_expiry = None
        if tts.tts is not None:
            (talker,) = tts.stage_pins
            (instance,) = (item for item in instances if item.instance_id == talker.instance_id)
            voice_expiry = require_voice(
                cursor, tts, realtime_component_plan(session.plan, "tts"), instance
            )
        return RealtimeAdmissionFacts(
            quota, authorities, instances, now_us(cast(ClockReader, cursor)), voice_expiry
        )
    except SessionRejectedError:
        raise AdmissionRejectedError("policy_or_resource_disabled") from None
    except OwnerRejectedError, SessionUnavailableError, LookupError, TypeError, ValueError:
        raise AdmissionRejectedError("reconciliation_required") from None


def _authority(cursor: AdmissionCursor, pool_id: str) -> OwnerAuthority:
    row = read_ownership(cursor, pool_id, lock=False)
    if row is None:
        raise AdmissionRejectedError("not_found")
    if row.owner_id is None:
        raise AdmissionRejectedError("policy_or_resource_disabled")
    return OwnerAuthority(pool_id, row.owner_id, row.fencing_token)
