"""ASGI composition root for the speech backend."""

from __future__ import annotations

import contextlib
import copy
import ssl
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from pydantic import AnyHttpUrl
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import Response

from speechnexus_backend import __version__
from speechnexus_backend.composition.realtime_session_runtime import (
    RealtimeSessionRuntime,
    realtime_asr_sdk_defaults,
    realtime_sessions_enabled,
    require_realtime_api_role,
)
from speechnexus_backend.runtimes.artifact_runtime import ArtifactRuntime
from speechnexus_backend.runtimes.asset_runtime import AssetRuntime, _select_asset_inspector
from speechnexus_backend.runtimes.audit_reader_runtime import AuditReaderRuntime
from speechnexus_backend.runtimes.batch_privilege_verifier import ApiMultiplexedPools
from speechnexus_backend.runtimes.binding_list_runtime import BindingListRuntime
from speechnexus_backend.runtimes.binding_runtime import (
    BindingAdminReaderRuntime,
    BindingDefaultsRuntime,
    BindingLifecycleRuntime,
    BindingRuntime,
)
from speechnexus_backend.runtimes.job_runtime import JobRuntime
from speechnexus_backend.runtimes.model_catalog_runtime import ModelCatalogRuntime
from speechnexus_backend.runtimes.model_instance_runtime import ModelInstanceRuntime
from speechnexus_backend.runtimes.profile_runtime import ProfileRuntime, _publication_authority
from speechnexus_backend.runtimes.pronunciation_runtime import (
    PronunciationPublisherRuntime,
    PronunciationRuntime,
    PronunciationWriterRuntime,
)
from speechnexus_backend.runtimes.quarantine_release_runtime import QuarantineReleaseRuntime
from speechnexus_backend.runtimes.resource_pool_runtime import ResourcePoolRuntime
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.runtimes.workspace_writer_runtime import WorkspaceWriterRuntime
from speechnexus_backend.speech.application.acoustic_preflight import AcousticInspectionService
from speechnexus_backend.speech.application.admin_observability import (
    AdminObservabilityService,
    TelemetryRollupSink,
)
from speechnexus_backend.speech.application.artifacts import ArtifactService
from speechnexus_backend.speech.application.assets import AssetService
from speechnexus_backend.speech.application.audit_events import AuditEventService
from speechnexus_backend.speech.application.binding_default_drafts import BindingDefaultDrafts
from speechnexus_backend.speech.application.binding_drafts import BindingDrafts
from speechnexus_backend.speech.application.binding_evidence import (
    BindingEvidenceReader,
    BindingEvidenceService,
)
from speechnexus_backend.speech.application.binding_publication import (
    BindingPublicationFacts,
)
from speechnexus_backend.speech.application.binding_summaries import BindingSummaryService
from speechnexus_backend.speech.application.capability_snapshot import CapabilityPolicy
from speechnexus_backend.speech.application.deletions import DeletionPlanner, SpeechDeletions
from speechnexus_backend.speech.application.gateway_lane_catalog import (
    GATEWAY_LANE_CATALOG_KEY,
)
from speechnexus_backend.speech.application.job_cancellation import (
    CancellationCapacity,
    JobCancellationService,
)
from speechnexus_backend.speech.application.model_instances import ModelInstanceService
from speechnexus_backend.speech.application.profile_drafts import ProfileDrafts
from speechnexus_backend.speech.application.pronunciation_drafts import (
    PronunciationReader,
    PronunciationSets,
    PronunciationWriter,
)
from speechnexus_backend.speech.application.public_jobs import PublicJobs
from speechnexus_backend.speech.application.quarantine_releases import (
    QuarantineReleaseService,
)
from speechnexus_backend.speech.application.readiness import (
    ReadinessProbe,
    ReadinessService,
)
from speechnexus_backend.speech.application.realtime_public_stream import RealtimePublicStream
from speechnexus_backend.speech.application.realtime_sessions import RealtimeSessions
from speechnexus_backend.speech.application.resource_pools import ResourcePoolService
from speechnexus_backend.speech.application.speech_synthesis import SpeechSynthesis
from speechnexus_backend.speech.application.transcription import Transcription
from speechnexus_backend.speech.application.voice_activations import VoiceActivations
from speechnexus_backend.speech.application.voice_catalogue import (
    VoiceCatalogue,
    VoiceFamilyCatalogue,
)
from speechnexus_backend.speech.application.voice_drafts import VoiceDrafts
from speechnexus_backend.speech.application.voice_publications import VoicePublications
from speechnexus_backend.speech.application.voice_retirements import VoiceRetirements
from speechnexus_backend.speech.application.workspaces import WorkspaceService
from speechnexus_backend.speech.domain.assets import AssetError, AssetPolicy
from speechnexus_backend.speech.domain.gateway_origin import (
    gateway_origin,
    require_safe_gateway_origin,
)
from speechnexus_backend.speech.domain.job_dispatch import parse_dispatch_kinds
from speechnexus_backend.speech.domain.job_prerequisites import WRITER_DSN
from speechnexus_backend.speech.infrastructure.admin_observability_postgres import (
    PostgresAdminObservabilityReads,
    PostgresTelemetryRollupWriter,
)
from speechnexus_backend.speech.infrastructure.artifacts_minio import (
    MinioArtifactObjects,
    MinioArtifactRemoval,
)
from speechnexus_backend.speech.infrastructure.artifacts_postgres import PostgresArtifactMetadata
from speechnexus_backend.speech.infrastructure.assets_minio import MinioAssetObjects
from speechnexus_backend.speech.infrastructure.assets_postgres import PostgresAssetMetadata
from speechnexus_backend.speech.infrastructure.audit_events_postgres import PostgresAuditEventReads
from speechnexus_backend.speech.infrastructure.binding_admin_reader_postgres import (
    PostgresBindingAdminReader,
)
from speechnexus_backend.speech.infrastructure.binding_defaults_postgres import (
    PostgresBindingDefaults,
)
from speechnexus_backend.speech.infrastructure.binding_drafts_postgres import PostgresBindingDrafts
from speechnexus_backend.speech.infrastructure.binding_lifecycle_postgres import (
    PostgresBindingLifecycle,
)
from speechnexus_backend.speech.infrastructure.binding_summaries_postgres import (
    PostgresBindingSummaryReads,
)
from speechnexus_backend.speech.infrastructure.deletion_executions_postgres import (
    PostgresDeletionExecutions,
)
from speechnexus_backend.speech.infrastructure.deletion_plans_postgres import PostgresDeletionPlans
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)
from speechnexus_backend.speech.infrastructure.gateway_job_cancellation import (
    GatewayJobCancellationStopper,
)
from speechnexus_backend.speech.infrastructure.gateway_realtime_stream import (
    GatewayRealtimeStreamClient,
)
from speechnexus_backend.speech.infrastructure.job_dispatch_postgres import PostgresLeaseSettler
from speechnexus_backend.speech.infrastructure.model_catalog_postgres import PostgresModelCatalog
from speechnexus_backend.speech.infrastructure.model_instances_postgres import (
    PostgresModelInstanceReads,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool
from speechnexus_backend.speech.infrastructure.profile_publications_postgres import PostgresProfiles
from speechnexus_backend.speech.infrastructure.pronunciation_drafts_postgres import (
    PostgresPronunciationDrafts,
)
from speechnexus_backend.speech.infrastructure.public_jobs_postgres import PostgresPublicJobs
from speechnexus_backend.speech.infrastructure.publications_postgres import PostgresPublications
from speechnexus_backend.speech.infrastructure.readiness import (
    CancellationDebtProbe,
    ObjectStorageReadinessProbe,
    PostgresReadinessProbe,
    StopEvidenceDebtProbe,
)
from speechnexus_backend.speech.infrastructure.realtime_admission_facts_postgres import (
    PostgresRealtimeAdmissionPlanner,
)
from speechnexus_backend.speech.infrastructure.realtime_gateway_routes import (
    GATEWAY_ROUTES_KEY,
    RealtimeGatewayRoute,
    parse_realtime_gateway_routes,
    realtime_gateway_tls,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)
from speechnexus_backend.speech.infrastructure.resource_pools_postgres import (
    PostgresResourcePoolReads,
)
from speechnexus_backend.speech.infrastructure.voice_activations_postgres import (
    PostgresVoiceActivations,
)
from speechnexus_backend.speech.infrastructure.voice_catalogue_postgres import (
    PostgresVoiceCatalogue,
)
from speechnexus_backend.speech.infrastructure.voice_drafts_postgres import PostgresVoiceDrafts
from speechnexus_backend.speech.infrastructure.voice_publications_postgres import (
    PostgresVoicePublications,
)
from speechnexus_backend.speech.infrastructure.voice_retirements_postgres import (
    PostgresVoiceRetirements,
)
from speechnexus_backend.speech.infrastructure.workspaces_postgres import (
    PostgresWorkspaceReads,
    PostgresWorkspaceWrites,
)
from speechnexus_backend.speech.interfaces.http.acoustic_voice import (
    create_acoustic_voice_router,
)
from speechnexus_backend.speech.interfaces.http.admin_observability import (
    TelemetryObservationMiddleware,
    create_admin_observability_router,
)
from speechnexus_backend.speech.interfaces.http.artifact_contract import artifact_http_contract
from speechnexus_backend.speech.interfaces.http.artifact_errors import artifact_error
from speechnexus_backend.speech.interfaces.http.artifacts import (
    PREFIX as ARTIFACT_PREFIX,
)
from speechnexus_backend.speech.interfaces.http.artifacts import create_artifact_router
from speechnexus_backend.speech.interfaces.http.asset_contract import asset_http_contract
from speechnexus_backend.speech.interfaces.http.asset_errors import asset_error
from speechnexus_backend.speech.interfaces.http.asset_ingress import AssetIngress
from speechnexus_backend.speech.interfaces.http.assets import create_asset_router
from speechnexus_backend.speech.interfaces.http.audit_events import create_audit_event_router
from speechnexus_backend.speech.interfaces.http.binding_contract import binding_http_contract
from speechnexus_backend.speech.interfaces.http.binding_evidence import (
    create_binding_evidence_router,
)
from speechnexus_backend.speech.interfaces.http.binding_ingress import BindingIngress
from speechnexus_backend.speech.interfaces.http.binding_lifecycle import (
    BindingLifecycle,
    create_binding_lifecycle_router,
)
from speechnexus_backend.speech.interfaces.http.bindings import create_binding_router
from speechnexus_backend.speech.interfaces.http.deletions import (
    create_deletion_router,
)
from speechnexus_backend.speech.interfaces.http.diagnostics import create_diagnostics_router
from speechnexus_backend.speech.interfaces.http.health import create_health_router
from speechnexus_backend.speech.interfaces.http.job_errors import job_error
from speechnexus_backend.speech.interfaces.http.jobs import PREFIX as JOB_PREFIX
from speechnexus_backend.speech.interfaces.http.jobs import create_job_router
from speechnexus_backend.speech.interfaces.http.method_errors import method_not_allowed_error
from speechnexus_backend.speech.interfaces.http.middleware import (
    RequestIdMiddleware,
    require_request_abort_capture,
)
from speechnexus_backend.speech.interfaces.http.model_bindings import (
    create_model_binding_list_router,
)
from speechnexus_backend.speech.interfaces.http.model_instances import create_model_instance_router
from speechnexus_backend.speech.interfaces.http.models import ModelCatalogue, create_model_router
from speechnexus_backend.speech.interfaces.http.profile_contract import profile_http_contract
from speechnexus_backend.speech.interfaces.http.profile_ingress import ProfileIngress
from speechnexus_backend.speech.interfaces.http.profiles import create_profile_router
from speechnexus_backend.speech.interfaces.http.pronunciation_sets import (
    create_pronunciation_sets_router,
    pronunciation_sets_http_contract,
)
from speechnexus_backend.speech.interfaces.http.pronunciations import (
    PronunciationIngress,
    create_pronunciation_router,
    pronunciation_http_contract,
)
from speechnexus_backend.speech.interfaces.http.quarantine_releases import (
    create_quarantine_release_router,
)
from speechnexus_backend.speech.interfaces.http.realtime_ingress import RealtimeIngress
from speechnexus_backend.speech.interfaces.http.realtime_operation import (
    create_realtime_operation_router,
)
from speechnexus_backend.speech.interfaces.http.realtime_sessions import (
    create_realtime_session_router,
)
from speechnexus_backend.speech.interfaces.http.realtime_stream import create_realtime_stream_router
from speechnexus_backend.speech.interfaces.http.resource_pools import (
    create_resource_pool_router,
)
from speechnexus_backend.speech.interfaces.http.speech import PREFIX as SPEECH_PREFIX
from speechnexus_backend.speech.interfaces.http.speech import create_speech_router
from speechnexus_backend.speech.interfaces.http.speech_errors import speech_error
from speechnexus_backend.speech.interfaces.http.transcriptions import (
    create_transcription_router,
)
from speechnexus_backend.speech.interfaces.http.unimplemented import (
    IMPLICIT_METHODS,
    assert_placeholder_ownership,
    create_unimplemented_router,
    is_unimplemented_path,
    methods_for_path,
)
from speechnexus_backend.speech.interfaces.http.voice_drafts import (
    create_voice_drafts_router,
    voice_drafts_http_contract,
)
from speechnexus_backend.speech.interfaces.http.voice_publications import (
    create_voice_publications_router,
)
from speechnexus_backend.speech.interfaces.http.voices import (
    create_voice_router,
    voice_http_contract,
    voice_retirement_http_contract,
)
from speechnexus_backend.speech.interfaces.http.workspace_contract import workspace_http_contract
from speechnexus_backend.speech.interfaces.http.workspaces import (
    PREFIX as WORKSPACE_PREFIX,
)
from speechnexus_backend.speech.interfaces.http.workspaces import (
    WorkspaceIngress,
    create_workspace_router,
    workspace_error,
)


class _SpeechAPI(FastAPI):
    _business_contracts_added = False
    _binding_defaults_enabled = False

    def openapi(self) -> dict[str, Any]:
        document = super().openapi()
        if not self._business_contracts_added:
            # Project the complete source schemas for implemented methods only.
            # Namespaced admin components coexist with the original asset ones.
            for contract in (
                asset_http_contract(),
                artifact_http_contract(),
                workspace_http_contract(),
                profile_http_contract(),
                pronunciation_http_contract(),
                pronunciation_sets_http_contract(),
                voice_http_contract(),
                voice_drafts_http_contract(),
                voice_retirement_http_contract(),
                binding_http_contract(producer=self._binding_defaults_enabled),
            ):
                surface = copy.deepcopy(contract)
                # Surfaces may describe different methods of one path (for
                # example the binding list GET beside the draft POST). Merge the
                # methods instead of dropping an operation another surface owns.
                for path, item in surface["paths"].items():
                    document["paths"].setdefault(path, {}).update(item)
                components = document.setdefault("components", {})
                for category, definitions in surface["components"].items():
                    namespace = components.setdefault(category, {})
                    for name, definition in definitions.items():
                        if name in namespace and namespace[name] != definition:
                            raise ValueError("Conflicting API contract component")
                        namespace[name] = definition
            self._business_contracts_added = True
        return document


class _PooledPostgresReadinessProbe:
    """Readiness probe borrowing from the bounded ``time_probe`` pool in multiplexed mode."""

    def __init__(self, pool: SpeechPool, *, timeout_seconds: float) -> None:
        self._pool = pool
        self._timeout_seconds = timeout_seconds

    @property
    def name(self) -> str:
        return "postgresql"

    def _query_sync(self) -> None:
        with self._pool.connection(timeout=max(0.1, self._timeout_seconds)) as connection:
            row = connection.execute("SELECT 1 AS ok").fetchone()
            if row is None or int(row["ok"]) != 1:
                raise RuntimeError("PostgreSQL readiness query returned an unexpected result")

    async def check(self) -> None:
        await run_in_threadpool(self._query_sync)


# A Job companion DSN selects a secondary pool that ``JobRuntime.open()`` builds;
# nothing outside ``JobRuntime`` reads it. With the writer identity blank, the
# companion key used to be accepted and ignored: the process started clean and the
# enabled capability kept answering its "not configured" 503, so an operator could
# not tell a typo or a missing writer from an intentional absence (#660).
_JOB_COMPANION_DATABASES = (
    (
        "job_admission_database_url",
        "SPEECHNEXUS_JOB_ADMISSION_DATABASE_URL",
        "the admission pool is created by the public Job writer runtime",
    ),
    (
        "voice_publisher_database_url",
        "SPEECHNEXUS_VOICE_PUBLISHER_DATABASE_URL",
        "the voice publisher pool is created by the public Job writer runtime",
    ),
)


def _refuse_job_companion_database_without_writer(settings: Settings) -> None:
    """Name a configured Job companion DSN that this process would never open.

    The refusal belongs to the composition root, not ``Settings``: a Job companion
    DSN is meaningful only for the API role that also configures the writer, and
    the injected-port tests build a settings object without ever composing a Job
    runtime. Naming both keys and the repair is what turns a silent 503 into an
    actionable startup error.
    """
    if settings.db_pool_mode == "multiplexed" or settings.job_writer_database_url is not None:
        return
    for field, variable, consequence in _JOB_COMPANION_DATABASES:
        if getattr(settings, field) is not None:
            raise ValueError(
                f"{variable} is configured but SPEECHNEXUS_JOB_WRITER_DATABASE_URL is blank; "
                f"{consequence}, so set SPEECHNEXUS_JOB_WRITER_DATABASE_URL or unset {variable}"
            )


def _build_readiness(
    settings: Settings,
    *,
    mux_pools: ApiMultiplexedPools | None = None,
) -> ReadinessService:
    pg_probe: ReadinessProbe = (
        _PooledPostgresReadinessProbe(
            mux_pools.time_probe_pool,
            timeout_seconds=settings.readiness_timeout_seconds,
        )
        if mux_pools is not None
        else PostgresReadinessProbe(
            settings.database_url.get_secret_value(),
            timeout_seconds=settings.readiness_timeout_seconds,
        )
    )
    probes: list[ReadinessProbe] = [
        pg_probe,
        ObjectStorageReadinessProbe(
            settings.object_storage_healthcheck_url,
            timeout_seconds=settings.readiness_timeout_seconds,
        ),
        # Reports accepted cancellations that cannot yet return capacity. It is
        # not a failing probe: /readyz is the deployment healthcheck, a stuck Job
        # must not take the API out of service, and a missing privilege must not
        # either (#852 review P1). It reads through its own optional DSN so the API
        # identity keeps its minimum data face; without one it reports
        # `unavailable (not configured)` instead of guessing.
        CancellationDebtProbe(
            (
                None
                if settings.readiness_cancellation_dsn is None
                else settings.readiness_cancellation_dsn.get_secret_value()
            ),
            schema=settings.database_schema,
            timeout_seconds=settings.readiness_timeout_seconds,
        ),
        # Reports `running` Jobs whose gateway reported failed/aborted without a verified
        # stop: the dispatch gate holds them rather than returning capacity nothing
        # proved released, and that refusal must be visible before it is fixed. Same
        # non-failing discipline and the same optional read-only DSN as the debt probe
        # above (#917 review M4).
        StopEvidenceDebtProbe(
            (
                None
                if settings.readiness_cancellation_dsn is None
                else settings.readiness_cancellation_dsn.get_secret_value()
            ),
            schema=settings.database_schema,
            timeout_seconds=settings.readiness_timeout_seconds,
        ),
    ]
    return ReadinessService(probes, timeout_seconds=settings.readiness_timeout_seconds)


def _realtime_gateway_connection(
    settings: Settings, targets: tuple[tuple[str, str], ...]
) -> tuple[tuple[RealtimeGatewayRoute, ...], ssl.SSLContext]:
    catalog = settings.load_gateway_lane_catalog()
    if settings.realtime_gateway_routes is not None:
        if settings.realtime_gateway_base_url is not None:
            raise ValueError(
                f"Configure either {GATEWAY_ROUTES_KEY} or SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL"
            )
        routes = parse_realtime_gateway_routes(settings.realtime_gateway_routes)
        missing = sorted(set(targets).difference(route.placement for route in routes))
        if missing:
            placements = ", ".join(f"{gateway}@{host}" for gateway, host in missing)
            raise ValueError(
                f"{GATEWAY_ROUTES_KEY} missing approved Gateway placements: {placements}"
            )
        return routes, realtime_gateway_tls(settings.realtime_gateway_ca_file)

    if catalog is not None and catalog.realtime_stream is not None:
        rt_lane = catalog.realtime_stream
        if rt_lane.routes:
            built_routes: list[RealtimeGatewayRoute] = []
            for spec in rt_lane.routes:
                cred = spec.credential or settings.execution_gateway_component_credential
                if cred is None:
                    raise ValueError(
                        "Realtime catalog route requires credential or "
                        "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"
                    )
                canonical = require_safe_gateway_origin(
                    spec.origin,
                    allow_plaintext_origin=settings.execution_gateway_allow_plaintext_origin,
                    label=f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream",
                )
                built_routes.append(
                    RealtimeGatewayRoute(
                        gateway_id=spec.gateway_id,
                        host_node_id=spec.host_node_id,
                        origin=canonical,
                        credential=cred,
                    )
                )
            missing = sorted(set(targets).difference(r.placement for r in built_routes))
            if missing:
                placements = ", ".join(f"{gateway}@{host}" for gateway, host in missing)
                raise ValueError(
                    f"{GATEWAY_LANE_CATALOG_KEY} missing approved Gateway placements: {placements}"
                )
            return tuple(built_routes), realtime_gateway_tls(settings.realtime_gateway_ca_file)
        if len(targets) != 1:
            raise ValueError(
                f"Multiple approved realtime Gateway placements require {GATEWAY_ROUTES_KEY}"
            )
        assert rt_lane.origin is not None
        credential = settings.execution_gateway_component_credential
        if credential is None:
            raise ValueError("Realtime requires SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL")
        canonical = require_safe_gateway_origin(
            rt_lane.origin,
            allow_plaintext_origin=settings.execution_gateway_allow_plaintext_origin,
            label=f"{GATEWAY_LANE_CATALOG_KEY} realtime_stream",
        )
        [(gateway_id, host_node_id)] = targets
        return (
            (
                RealtimeGatewayRoute(
                    gateway_id=gateway_id,
                    host_node_id=host_node_id,
                    origin=canonical,
                    credential=credential,
                ),
            ),
            realtime_gateway_tls(settings.realtime_gateway_ca_file),
        )

    if len(targets) != 1:
        raise ValueError(
            f"Multiple approved realtime Gateway placements require {GATEWAY_ROUTES_KEY}"
        )
    base_url = settings.realtime_gateway_base_url or settings.execution_gateway_base_url
    credential = settings.execution_gateway_component_credential
    if base_url is None or credential is None:
        raise ValueError(
            "Realtime requires SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL or "
            "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL and "
            "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL"
        )
    key = (
        "SPEECHNEXUS_REALTIME_GATEWAY_BASE_URL"
        if settings.realtime_gateway_base_url is not None
        else "SPEECHNEXUS_EXECUTION_GATEWAY_BASE_URL"
    )
    canonical, origin = gateway_origin(str(base_url), label=key)
    if origin.scheme != "https":
        raise ValueError(f"{key} must use HTTPS for realtime")
    [(gateway_id, host_node_id)] = targets
    route = RealtimeGatewayRoute(
        gateway_id=gateway_id, host_node_id=host_node_id, origin=canonical, credential=credential
    )
    return (route,), realtime_gateway_tls(settings.realtime_gateway_ca_file)


async def _open_realtime_gateway(
    resources: AsyncExitStack,
    settings: Settings,
    route: RealtimeGatewayRoute,
    tls: ssl.SSLContext,
    *,
    peer_clients: tuple[GatewayRealtimeStreamClient, ...] = (),
) -> GatewayRealtimeStreamClient:
    endpoint_settings = settings.model_copy(
        update={
            "execution_gateway_base_url": AnyHttpUrl(route.origin),
            "execution_gateway_component_credential": route.credential,
        }
    )
    ssl_ctx = tls if route.origin.startswith("https:" + "//") else None
    gateway = await resources.enter_async_context(
        GatewayExecutionClient.from_settings(endpoint_settings, ssl_context=ssl_ctx)
    )
    return GatewayRealtimeStreamClient.from_settings(
        endpoint_settings,
        gateway=gateway,
        gateway_id=route.gateway_id,
        host_node_id=route.host_node_id,
        ssl_context=ssl_ctx,
        peer_clients=peer_clients,
    )


def create_app(
    *,
    settings: Settings | None = None,
    readiness: ReadinessService | None = None,
    assets: AssetService | None = None,
    artifacts: ArtifactService | None = None,
    workspaces: WorkspaceService | None = None,
    resource_pools: ResourcePoolService | None = None,
    binding_summaries: BindingSummaryService | None = None,
    audit_events: AuditEventService | None = None,
    model_instances: ModelInstanceService | None = None,
    profiles: ProfileDrafts | None = None,
    bindings: BindingDrafts | None = None,
    binding_defaults: BindingDefaultDrafts | None = None,
    binding_publication_facts: BindingPublicationFacts | None = None,
    binding_evidence: BindingEvidenceReader | None = None,
    binding_lifecycle: BindingLifecycle | None = None,
    pronunciations: PronunciationReader | None = None,
    pronunciation_writer: PronunciationWriter | None = None,
    pronunciation_publisher: PronunciationWriter | None = None,
    catalogue: ModelCatalogue | None = None,
    voices: VoiceCatalogue | None = None,
    voice_drafts: VoiceDrafts | None = None,
    voice_publications: VoicePublications | None = None,
    voice_retirements: VoiceRetirements | None = None,
    voice_activations: VoiceActivations | None = None,
    acoustic_inspection: AcousticInspectionService | None = None,
    jobs: PublicJobs | None = None,
    deletions: DeletionPlanner | None = None,
    job_confirmation: JobCancellationService | None = None,
    speech: SpeechSynthesis | None = None,
    transcriptions: Transcription | None = None,
    realtime_sessions: RealtimeSessions | None = None,
    realtime_public_stream: RealtimePublicStream | None = None,
    quarantine_releases: QuarantineReleaseService | None = None,
    admin_observability: AdminObservabilityService | None = None,
    telemetry_sink: TelemetryRollupSink | None = None,
    diagnostics_checks: Callable[[], tuple[dict[str, object], ...]] | None = None,
    mux_pools: ApiMultiplexedPools | None = None,
) -> FastAPI:
    """Create an API instance with explicit dependencies for tests and deployment."""

    resolved_settings = settings or Settings()
    if resolved_settings.process_role != "api" and (
        resolved_settings.api_mux_database_url is not None
        or resolved_settings.realtime_mux_database_url is not None
        or resolved_settings.time_probe_database_url is not None
    ):
        raise ValueError("Configure an explicit API multiplexed carrier identity")
    if resolved_settings.realtime_mux_database_url is not None:
        raise ValueError(
            "SPEECHNEXUS_REALTIME_MUX_DATABASE_URL is only consumed by "
            "SPEECHNEXUS_PROCESS_ROLE=realtime-gateway"
        )
    is_mux = resolved_settings.db_pool_mode == "multiplexed"
    _refuse_job_companion_database_without_writer(resolved_settings)
    require_realtime_api_role(resolved_settings)
    if resolved_settings.realtime_gateway_routes is not None and not realtime_sessions_enabled(
        resolved_settings
    ):
        raise ValueError(f"{GATEWAY_ROUTES_KEY} requires realtime sessions enabled on the API")
    sdk_defaults = realtime_asr_sdk_defaults(resolved_settings)

    producer = (
        binding_defaults is not None
        or resolved_settings.binding_defaults_writer_database_url is not None
    )
    if producer and (
        bindings is not None or resolved_settings.binding_writer_database_url is not None
    ):
        raise ValueError("Configure one explicit binding writer mode")

    active_mux_pools: ApiMultiplexedPools | None = (
        (mux_pools or ApiMultiplexedPools.from_settings(resolved_settings)) if is_mux else None
    )
    mux_closers: list[Callable[[], Any]] = []
    mux_asset_startup: Callable[[], None] | None = None

    realtime_settings_for_runtime = (
        resolved_settings.model_copy(
            update={"realtime_session_database_url": resolved_settings.api_mux_database_url}
        )
        if is_mux
        and resolved_settings.realtime_session_database_url is None
        and realtime_sessions_enabled(resolved_settings)
        else resolved_settings
    )
    realtime_runtime = (
        RealtimeSessionRuntime(realtime_settings_for_runtime)
        if realtime_sessions_enabled(resolved_settings)
        and (realtime_sessions is None or realtime_public_stream is None)
        else None
    )
    realtime_gateway_connection = (
        _realtime_gateway_connection(resolved_settings, realtime_runtime.gateway_targets)
        if realtime_runtime is not None and realtime_public_stream is None
        else None
    )
    assembled_realtime_stream: RealtimePublicStream | None = None
    mux_realtime_store: PostgresRealtimeSessions | None = None
    mux_realtime_sessions: RealtimeSessions | None = None
    if is_mux and realtime_runtime is not None:
        assert active_mux_pools is not None
        max_rt_cmd_bytes = 65_536
        rt_pool = active_mux_pools.write_pool(
            "sn_realtime_session",
            timeout_seconds=resolved_settings.realtime_session_transaction_timeout_seconds,
        )
        mux_realtime_store = PostgresRealtimeSessions(
            rt_pool,
            realtime_runtime._resolve,
            check_workspace=realtime_runtime._policy.check_workspace,
            timeout_seconds=resolved_settings.realtime_session_transaction_timeout_seconds,
            prepare_connection=PostgresRealtimeAdmissionPlanner(
                realtime_runtime._recipes, max_command_bytes=max_rt_cmd_bytes
            ),
            max_command_bytes=max_rt_cmd_bytes,
            shared_tts_slot=resolved_settings.effective_speech_shared_tts_slot_enabled,
        )
        mux_realtime_sessions = RealtimeSessions(
            mux_realtime_store,
            deployment_id=realtime_runtime.deployment_id,
            default_workspace_id=resolved_settings.capability_default_workspace_id,
        )

    def get_realtime_sessions() -> RealtimeSessions | None:
        if realtime_sessions is not None:
            return realtime_sessions
        if is_mux:
            return mux_realtime_sessions
        return realtime_runtime.sessions if realtime_runtime is not None else None

    def get_realtime_stream() -> RealtimePublicStream | None:
        if realtime_public_stream is not None:
            return realtime_public_stream
        if is_mux and mux_realtime_store is not None:
            return assembled_realtime_stream
        if realtime_runtime is not None and realtime_runtime.store is not None:
            return assembled_realtime_stream
        return None

    resolved_readiness = readiness or _build_readiness(
        resolved_settings, mux_pools=active_mux_pools
    )

    runtime: AssetRuntime | None = None
    workspace_writer_runtime: WorkspaceWriterRuntime | None = None
    asset_service: AssetService | None = assets
    workspace_service: WorkspaceService | None = workspaces

    if is_mux:
        assert active_mux_pools is not None
        if assets is None and resolved_settings.object_storage_access_key is not None:
            assert resolved_settings.object_storage_secret_key is not None
            inspector, close_inspector = _select_asset_inspector(resolved_settings)
            if close_inspector is not None:
                mux_closers.append(close_inspector)
            mux_asset_objects = MinioAssetObjects(
                str(resolved_settings.object_storage_endpoint),
                resolved_settings.object_storage_bucket,
                resolved_settings.object_storage_access_key.get_secret_value(),
                resolved_settings.object_storage_secret_key.get_secret_value(),
            )
            mux_closers.append(mux_asset_objects.close)
            api_asset_pool = active_mux_pools.write_pool("sn_api")
            mux_asset_metadata = PostgresAssetMetadata(
                api_asset_pool, namespace_digest=mux_asset_objects.namespace_digest
            )
            asset_service = AssetService(
                mux_asset_metadata,
                mux_asset_objects,
                inspector,
                AssetPolicy(
                    default_ttl_seconds=resolved_settings.asset_default_ttl_seconds,
                    max_bytes=resolved_settings.asset_max_bytes,
                    max_reference_duration_ms=(
                        resolved_settings.audio_inspection_max_reference_duration_ms
                    ),
                ),
            )

            def _init_mux_asset_namespace() -> None:
                try:
                    mux_asset_metadata.check_namespace()
                except AssetError as error:
                    if error.code != "asset_storage_namespace_unbound":
                        raise
                    mux_asset_objects.check_writes_available()
                    mux_asset_metadata.check_namespace(initialize=True)
                else:
                    mux_asset_objects.check_writes_available()

            mux_asset_startup = _init_mux_asset_namespace
            if workspace_service is None:
                ws_reads = WorkspaceService(PostgresWorkspaceReads(api_asset_pool))
                ws_writes = PostgresWorkspaceWrites(
                    active_mux_pools.write_pool("sn_workspace_writer"),
                    timeout_seconds=3.0,
                )
                workspace_service = ws_reads.with_writes(ws_writes)
    else:
        runtime = (
            AssetRuntime(resolved_settings)
            if assets is None and resolved_settings.object_storage_access_key is not None
            else None
        )
        asset_service = assets or (runtime.service if runtime is not None else None)
        workspace_service = workspaces or (runtime.workspaces if runtime is not None else None)
        workspace_writer_runtime = (
            WorkspaceWriterRuntime(resolved_settings)
            if workspaces is None
            and workspace_service is not None
            and resolved_settings.workspace_writer_database_url is not None
            else None
        )
        if workspace_writer_runtime is not None and workspace_service is not None:
            # Reads keep the asset role; only the two writes use the writer identity.
            workspace_service = workspace_service.with_writes(workspace_writer_runtime)

    mux_resource_pools: ResourcePoolService | None = None
    resource_pool_runtime: ResourcePoolRuntime | None = None
    if is_mux and resource_pools is None:
        assert active_mux_pools is not None
        mux_resource_pools = ResourcePoolService(
            PostgresResourcePoolReads(
                active_mux_pools.read_pool(
                    "sn_resource_pool_reader",
                    timeout_seconds=resolved_settings.resource_pool_read_timeout_seconds,
                ),
                timeout_seconds=resolved_settings.resource_pool_read_timeout_seconds,
            )
        )
    elif not is_mux:
        resource_pool_runtime = (
            ResourcePoolRuntime(resolved_settings)
            if resource_pools is None
            and resolved_settings.resource_pool_reader_database_url is not None
            else None
        )

    def get_resource_pools() -> ResourcePoolService | None:
        if resource_pools is not None:
            return resource_pools
        if is_mux:
            return mux_resource_pools
        return resource_pool_runtime.service if resource_pool_runtime is not None else None

    mux_admin_observability: AdminObservabilityService | None = None
    mux_telemetry_sink: TelemetryRollupSink | None = None
    if is_mux:
        assert active_mux_pools is not None
        if admin_observability is None:
            mux_admin_observability = AdminObservabilityService(
                PostgresAdminObservabilityReads(
                    active_mux_pools.read_pool(
                        "sn_admin_observability_reader",
                        timeout_seconds=resolved_settings.admin_observability_read_timeout_seconds,
                    ),
                    timeout_seconds=resolved_settings.admin_observability_read_timeout_seconds,
                )
            )
        if telemetry_sink is None:
            mux_telemetry_sink = PostgresTelemetryRollupWriter(
                active_mux_pools.write_pool("sn_telemetry_writer")
            )

    def get_admin_observability() -> AdminObservabilityService | None:
        if admin_observability is not None:
            return admin_observability
        if is_mux:
            return mux_admin_observability
        return None

    def get_telemetry_sink() -> TelemetryRollupSink | None:
        if telemetry_sink is not None:
            return telemetry_sink
        if is_mux:
            return mux_telemetry_sink
        return None

    mux_binding_summaries: BindingSummaryService | None = None
    binding_list_runtime: BindingListRuntime | None = None
    if is_mux and binding_summaries is None:
        assert active_mux_pools is not None
        mux_binding_summaries = BindingSummaryService(
            PostgresBindingSummaryReads(
                active_mux_pools.read_pool(
                    "sn_binding_list_reader",
                    timeout_seconds=resolved_settings.binding_list_read_timeout_seconds,
                ),
                timeout_seconds=resolved_settings.binding_list_read_timeout_seconds,
            )
        )
    elif not is_mux:
        binding_list_runtime = (
            BindingListRuntime(resolved_settings)
            if binding_summaries is None
            and resolved_settings.binding_list_reader_database_url is not None
            else None
        )

    def get_binding_summaries() -> BindingSummaryService | None:
        if binding_summaries is not None:
            return binding_summaries
        if is_mux:
            return mux_binding_summaries
        return binding_list_runtime.service if binding_list_runtime is not None else None

    mux_audit_events: AuditEventService | None = None
    audit_runtime: AuditReaderRuntime | None = None
    if is_mux and audit_events is None:
        assert active_mux_pools is not None
        mux_audit_events = AuditEventService(
            PostgresAuditEventReads(
                active_mux_pools.read_pool(
                    "sn_audit_reader",
                    timeout_seconds=resolved_settings.audit_read_timeout_seconds,
                ),
                timeout_seconds=resolved_settings.audit_read_timeout_seconds,
            )
        )
    elif not is_mux:
        audit_runtime = (
            AuditReaderRuntime(resolved_settings)
            if audit_events is None and resolved_settings.audit_reader_database_url is not None
            else None
        )

    def get_audit_events() -> AuditEventService | None:
        if audit_events is not None:
            return audit_events
        if is_mux:
            return mux_audit_events
        return audit_runtime.service if audit_runtime is not None else None

    # High-sensitivity role: NEVER multiplexed onto sn_api_mux (WS-1 §2.1).
    quarantine_release_runtime = (
        QuarantineReleaseRuntime(resolved_settings)
        if quarantine_releases is None
        and resolved_settings.quarantine_release_database_url is not None
        else None
    )

    def get_quarantine_releases() -> QuarantineReleaseService | None:
        if quarantine_releases is not None:
            return quarantine_releases
        return (
            quarantine_release_runtime.service if quarantine_release_runtime is not None else None
        )

    mux_model_instances: ModelInstanceService | None = None
    model_instance_runtime: ModelInstanceRuntime | None = None
    if is_mux and model_instances is None:
        assert active_mux_pools is not None
        mux_model_instances = ModelInstanceService(
            PostgresModelInstanceReads(
                active_mux_pools.read_pool(
                    "sn_model_instance_reader",
                    timeout_seconds=resolved_settings.model_instance_read_timeout_seconds,
                ),
                timeout_seconds=resolved_settings.model_instance_read_timeout_seconds,
            )
        )
    elif not is_mux:
        model_instance_runtime = (
            ModelInstanceRuntime(resolved_settings)
            if model_instances is None
            and resolved_settings.model_instance_reader_database_url is not None
            else None
        )

    def get_model_instances() -> ModelInstanceService | None:
        if model_instances is not None:
            return model_instances
        if is_mux:
            return mux_model_instances
        return model_instance_runtime.service if model_instance_runtime is not None else None

    mux_artifacts: ArtifactService | None = None
    artifact_runtime: ArtifactRuntime | None = None
    if is_mux:
        if (
            artifacts is None
            and resolved_settings.object_storage_access_key is not None
            and resolved_settings.object_storage_secret_key is not None
        ):
            assert active_mux_pools is not None
            mux_artifact_objects = MinioArtifactObjects(
                str(resolved_settings.object_storage_endpoint),
                resolved_settings.object_storage_bucket,
                resolved_settings.object_storage_access_key.get_secret_value(),
                resolved_settings.object_storage_secret_key.get_secret_value(),
            )
            mux_closers.append(mux_artifact_objects.close)
            mux_artifacts = ArtifactService(
                PostgresArtifactMetadata(
                    active_mux_pools.read_pool(
                        "sn_artifact_reader",
                        timeout_seconds=resolved_settings.artifact_read_timeout_seconds,
                    ),
                    timeout_seconds=resolved_settings.artifact_read_timeout_seconds,
                ),
                mux_artifact_objects,
                resolved_settings.capability_default_workspace_id,
            )
    else:
        artifact_runtime = (
            ArtifactRuntime(resolved_settings)
            if artifacts is None
            and resolved_settings.artifact_reader_database_url is not None
            and resolved_settings.object_storage_access_key is not None
            else None
        )

    def get_artifacts() -> ArtifactService | None:
        if artifacts is not None:
            return artifacts
        if is_mux:
            return mux_artifacts
        return artifact_runtime.service if artifact_runtime is not None else None

    mux_profiles: PostgresProfiles | None = None
    profile_runtime: ProfileRuntime | None = None
    if is_mux:
        if profiles is None and (
            resolved_settings.profile_writer_database_url is not None
            or resolved_settings.profile_publication_evidence_file is not None
        ):
            assert active_mux_pools is not None
            authority = _publication_authority(resolved_settings)
            mux_profiles = PostgresProfiles(
                active_mux_pools.write_pool(
                    "sn_profile_writer",
                    timeout_seconds=resolved_settings.profile_transaction_timeout_seconds,
                ),
                timeout_seconds=resolved_settings.profile_transaction_timeout_seconds,
                verifier=authority,
            )
    else:
        profile_runtime = (
            ProfileRuntime(resolved_settings)
            if profiles is None
            and (
                resolved_settings.profile_writer_database_url is not None
                or resolved_settings.profile_publication_evidence_file is not None
            )
            else None
        )

    def get_profiles() -> ProfileDrafts | None:
        if profiles is not None:
            return profiles
        if is_mux:
            return mux_profiles
        return profile_runtime.provider if profile_runtime is not None else None

    mux_pronunciation_reader: PostgresPronunciationDrafts | None = None
    mux_pronunciation_writer: PostgresPronunciationDrafts | None = None
    mux_pronunciation_publisher: PostgresPronunciationDrafts | None = None
    pronunciation_runtime: PronunciationRuntime | None = None
    pronunciation_writer_runtime: PronunciationWriterRuntime | None = None
    pronunciation_publisher_runtime: PronunciationPublisherRuntime | None = None
    if is_mux:
        assert active_mux_pools is not None
        if (
            pronunciations is None
            and resolved_settings.pronunciation_reader_database_url is not None
        ):
            mux_pronunciation_reader = PostgresPronunciationDrafts(
                active_mux_pools.read_pool(
                    "sn_pronunciation_reader",
                    timeout_seconds=resolved_settings.pronunciation_read_timeout_seconds,
                ),
                timeout_seconds=resolved_settings.pronunciation_read_timeout_seconds,
                include_publication=True,
            )
        if (
            pronunciation_writer is None
            and resolved_settings.pronunciation_writer_database_url is not None
        ):
            mux_pronunciation_writer = PostgresPronunciationDrafts(
                active_mux_pools.write_pool(
                    "sn_pronunciation_writer",
                    timeout_seconds=resolved_settings.pronunciation_transaction_timeout_seconds,
                ),
                timeout_seconds=resolved_settings.pronunciation_transaction_timeout_seconds,
                include_publication=False,
            )
        if (
            pronunciation_publisher is None
            and resolved_settings.pronunciation_publisher_database_url is not None
        ):
            mux_pronunciation_publisher = PostgresPronunciationDrafts(
                active_mux_pools.write_pool(
                    "sn_pronunciation_publisher",
                    timeout_seconds=resolved_settings.pronunciation_transaction_timeout_seconds,
                ),
                timeout_seconds=resolved_settings.pronunciation_transaction_timeout_seconds,
                include_publication=False,
            )
    else:
        pronunciation_runtime = (
            PronunciationRuntime(resolved_settings)
            if pronunciations is None
            and resolved_settings.pronunciation_reader_database_url is not None
            else None
        )
        pronunciation_writer_runtime = (
            PronunciationWriterRuntime(resolved_settings)
            if pronunciation_writer is None
            and resolved_settings.pronunciation_writer_database_url is not None
            else None
        )
        pronunciation_publisher_runtime = (
            PronunciationPublisherRuntime(resolved_settings)
            if pronunciation_publisher is None
            and resolved_settings.pronunciation_publisher_database_url is not None
            else None
        )

    def get_pronunciations() -> PronunciationReader | None:
        if pronunciations is not None:
            return pronunciations
        if is_mux:
            return mux_pronunciation_reader
        return pronunciation_runtime.provider if pronunciation_runtime is not None else None

    def get_pronunciation_sets() -> PronunciationSets | None:
        if pronunciations is not None:
            return cast(PronunciationSets, pronunciations)
        if is_mux:
            return mux_pronunciation_reader
        return pronunciation_runtime.provider if pronunciation_runtime is not None else None

    def get_pronunciation_writer() -> PronunciationWriter | None:
        if pronunciation_writer is not None:
            return pronunciation_writer
        if is_mux:
            return mux_pronunciation_writer or mux_pronunciation_publisher
        if pronunciation_writer_runtime is not None:
            return pronunciation_writer_runtime.provider
        return (
            pronunciation_publisher_runtime.provider
            if pronunciation_publisher_runtime is not None
            else None
        )

    def get_pronunciation_publisher() -> PronunciationWriter | None:
        if pronunciation_publisher is not None:
            return pronunciation_publisher
        if is_mux:
            return mux_pronunciation_publisher
        return (
            pronunciation_publisher_runtime.provider
            if pronunciation_publisher_runtime is not None
            else None
        )

    mux_catalogue: PostgresModelCatalog | None = None
    mux_voices: PostgresVoiceCatalogue | None = None
    catalogue_runtime: ModelCatalogRuntime | None = None
    if is_mux:
        assert active_mux_pools is not None
        cat_pool = active_mux_pools.read_pool(
            "sn_catalog_reader",
            timeout_seconds=resolved_settings.model_catalog_read_timeout_seconds,
        )
        if catalogue is None:
            mux_catalogue = PostgresModelCatalog(
                cat_pool, timeout_seconds=resolved_settings.model_catalog_read_timeout_seconds
            )
        if voices is None:
            mux_voices = PostgresVoiceCatalogue(
                cat_pool, timeout_seconds=resolved_settings.model_catalog_read_timeout_seconds
            )
    else:
        catalogue_runtime = (
            ModelCatalogRuntime(resolved_settings)
            if catalogue is None and resolved_settings.model_catalog_reader_database_url is not None
            else None
        )

    def get_catalogue() -> ModelCatalogue | None:
        if catalogue is not None:
            return catalogue
        if is_mux:
            return mux_catalogue
        return catalogue_runtime.catalogue if catalogue_runtime is not None else None

    def get_voices() -> VoiceCatalogue | None:
        if voices is not None:
            return voices
        if is_mux:
            return mux_voices
        return catalogue_runtime.voices if catalogue_runtime is not None else None

    capability_policy = CapabilityPolicy(
        deployment_id=(
            f"{resolved_settings.environment}:{resolved_settings.service_name}:"
            f"{resolved_settings.database_schema}"
        ),
        workspace_id=resolved_settings.capability_default_workspace_id,
        policy_revision=resolved_settings.capability_policy_revision,
        max_audio_bytes=resolved_settings.asset_max_bytes,
        max_text_codepoints=resolved_settings.capability_max_text_codepoints,
        max_segment_ms=resolved_settings.capability_max_segment_ms,
        max_realtime_session_ms=resolved_settings.capability_max_realtime_session_ms,
        max_queue_wait_ms=resolved_settings.capability_max_queue_wait_ms,
    )

    mux_jobs: PublicJobs | None = None
    mux_deletion_plans: SpeechDeletions | None = None
    mux_voice_drafts: VoiceDrafts | None = None
    mux_voice_publications: VoicePublications | None = None
    mux_capacity_release: CancellationCapacity | None = None
    job_runtime: JobRuntime | None = None
    if is_mux and jobs is None:
        assert active_mux_pools is not None
        raw_kinds = resolved_settings.job_dispatch_kinds
        dispatch_kinds = None if raw_kinds is None else parse_dispatch_kinds(raw_kinds)
        job_writer_pool = active_mux_pools.write_pool(
            "sn_job_writer", timeout_seconds=resolved_settings.job_transaction_timeout_seconds
        )
        job_admission_pool = active_mux_pools.write_pool(
            "sn_job_admission", timeout_seconds=resolved_settings.job_transaction_timeout_seconds
        )
        job_cancel_pool = active_mux_pools.write_pool(
            "sn_api", timeout_seconds=resolved_settings.job_transaction_timeout_seconds
        )
        job_adapter = PostgresPublicJobs(
            job_writer_pool,
            admission_pool=job_admission_pool,
            require_admission=True,
            timeout_seconds=resolved_settings.job_transaction_timeout_seconds,
            storage_bucket=resolved_settings.object_storage_bucket,
            admission_unavailable_detail=None,
        )
        mux_jobs = PublicJobs(job_adapter, job_adapter, dispatch_kinds=dispatch_kinds)
        mux_capacity_release = CancellationCapacity(
            PostgresLeaseSettler(
                job_cancel_pool,
                timeout_seconds=resolved_settings.job_transaction_timeout_seconds,
            ).release_sync
        )
        del_objects: MinioAssetObjects | None = None
        art_del_objects: MinioArtifactRemoval | None = None
        if (
            resolved_settings.object_storage_access_key is not None
            and resolved_settings.object_storage_secret_key is not None
        ):
            del_objects = MinioAssetObjects(
                str(resolved_settings.object_storage_endpoint),
                resolved_settings.object_storage_bucket,
                resolved_settings.object_storage_access_key.get_secret_value(),
                resolved_settings.object_storage_secret_key.get_secret_value(),
            )
            art_del_objects = MinioArtifactRemoval(
                str(resolved_settings.object_storage_endpoint),
                resolved_settings.object_storage_bucket,
                resolved_settings.object_storage_access_key.get_secret_value(),
                resolved_settings.object_storage_secret_key.get_secret_value(),
            )
            mux_closers.extend((del_objects.close, art_del_objects.close))
        mux_deletion_plans = SpeechDeletions(
            PostgresDeletionPlans(
                job_writer_pool,
                timeout_seconds=resolved_settings.job_transaction_timeout_seconds,
                deployment_id=resolved_settings.realtime_deployment_id,
            ),
            workspace_id=resolved_settings.capability_default_workspace_id,
            executions=PostgresDeletionExecutions(
                job_writer_pool,
                timeout_seconds=resolved_settings.job_transaction_timeout_seconds,
                deployment_id=resolved_settings.realtime_deployment_id,
            ),
            purge=del_objects,
            artifact_purge=art_del_objects,
        )
        mux_voice_drafts = VoiceDrafts(mux_jobs, PostgresVoiceDrafts(job_writer_pool))
        if resolved_settings.voice_publisher_database_url is not None:
            mux_voice_publications = VoicePublications(
                PostgresVoicePublications(
                    active_mux_pools.write_pool(
                        "sn_voice_publisher",
                        timeout_seconds=resolved_settings.job_transaction_timeout_seconds,
                    ),
                    timeout_seconds=resolved_settings.job_transaction_timeout_seconds,
                )
            )
    elif not is_mux:
        job_runtime = (
            JobRuntime(resolved_settings)
            if jobs is None and resolved_settings.job_writer_database_url is not None
            else None
        )

    def get_jobs() -> PublicJobs | None:
        if jobs is not None:
            return jobs
        if is_mux:
            return mux_jobs
        return job_runtime.jobs if job_runtime is not None else None

    def get_deletion_plans() -> DeletionPlanner | None:
        if deletions is not None:
            return deletions
        if is_mux:
            return mux_deletion_plans
        return job_runtime.deletion_plans if job_runtime is not None else None

    def job_unavailable_detail() -> str | None:
        if jobs is not None or job_runtime is not None or mux_jobs is not None:
            return None
        if resolved_settings.job_writer_database_url is not None:
            return None
        return WRITER_DSN.detail

    def get_voice_drafts() -> VoiceDrafts | None:
        if voice_drafts is not None:
            return voice_drafts
        if is_mux:
            return mux_voice_drafts
        return job_runtime.voice_drafts if job_runtime is not None else None

    def get_voice_publications() -> VoicePublications | None:
        if voice_publications is not None:
            return voice_publications
        if is_mux:
            return mux_voice_publications
        return job_runtime.voice_publications if job_runtime is not None else None

    def get_job_confirmation() -> JobCancellationService | None:
        if job_confirmation is not None:
            return job_confirmation
        jobs_service = get_jobs()
        capacity = (
            mux_capacity_release
            if is_mux
            else (job_runtime.capacity_release if job_runtime is not None else None)
        )
        if (
            jobs_service is None
            or capacity is None
            or resolved_settings.execution_gateway_base_url is None
            or resolved_settings.execution_gateway_component_credential is None
        ):
            return None
        return JobCancellationService(
            jobs_service, GatewayJobCancellationStopper(resolved_settings), capacity
        )

    mux_bindings: PostgresBindingDrafts | None = None
    mux_binding_defaults: PostgresBindingDefaults | None = None
    binding_runtime: BindingRuntime | None = None
    binding_defaults_runtime: BindingDefaultsRuntime | None = None
    if is_mux:
        assert active_mux_pools is not None
        if producer and binding_defaults is None:
            mux_binding_defaults = PostgresBindingDefaults(
                active_mux_pools.write_pool(
                    "sn_binding_defaults_writer",
                    timeout_seconds=resolved_settings.binding_transaction_timeout_seconds,
                ),
                timeout_seconds=resolved_settings.binding_transaction_timeout_seconds,
            )
        elif not producer and bindings is None:
            mux_bindings = PostgresBindingDrafts(
                active_mux_pools.write_pool(
                    "sn_binding_writer",
                    timeout_seconds=resolved_settings.binding_transaction_timeout_seconds,
                ),
                timeout_seconds=resolved_settings.binding_transaction_timeout_seconds,
            )
    else:
        binding_runtime = (
            BindingRuntime(resolved_settings)
            if bindings is None and resolved_settings.binding_writer_database_url is not None
            else None
        )
        binding_defaults_runtime = (
            BindingDefaultsRuntime(resolved_settings)
            if binding_defaults is None
            and resolved_settings.binding_defaults_writer_database_url is not None
            else None
        )

    def get_bindings() -> BindingDrafts | BindingDefaultDrafts | None:
        if producer:
            if binding_defaults is not None:
                return binding_defaults
            if is_mux:
                return mux_binding_defaults
            return (
                binding_defaults_runtime.provider if binding_defaults_runtime is not None else None
            )
        if bindings is not None:
            return bindings
        if is_mux:
            return mux_bindings
        return binding_runtime.provider if binding_runtime is not None else None

    mux_binding_admin: PostgresBindingAdminReader | None = None
    binding_admin_runtime: BindingAdminReaderRuntime | None = None
    if is_mux and binding_publication_facts is None:
        assert active_mux_pools is not None
        mux_binding_admin = PostgresBindingAdminReader(
            active_mux_pools.read_pool(
                "sn_binding_admin_reader",
                timeout_seconds=resolved_settings.binding_transaction_timeout_seconds,
            ),
            timeout_seconds=resolved_settings.binding_transaction_timeout_seconds,
        )
    elif not is_mux:
        binding_admin_runtime = (
            BindingAdminReaderRuntime(resolved_settings)
            if binding_publication_facts is None
            and resolved_settings.binding_admin_reader_database_url is not None
            else None
        )

    def get_binding_publication_facts() -> BindingPublicationFacts | None:
        if binding_publication_facts is not None:
            return binding_publication_facts
        if is_mux:
            return mux_binding_admin
        return binding_admin_runtime.provider if binding_admin_runtime is not None else None

    def get_binding_evidence() -> BindingEvidenceService | None:
        if binding_evidence is not None:
            return BindingEvidenceService(binding_evidence)
        if is_mux and mux_binding_admin is not None:
            return BindingEvidenceService(mux_binding_admin)
        if binding_admin_runtime is not None and binding_admin_runtime.provider is not None:
            return BindingEvidenceService(binding_admin_runtime.provider)
        return None

    mux_binding_lifecycle: PostgresBindingLifecycle | None = None
    mux_voice_retirements: PostgresVoiceRetirements | None = None
    mux_voice_activations: PostgresVoiceActivations | None = None
    binding_lifecycle_runtime: BindingLifecycleRuntime | None = None
    if is_mux:
        assert active_mux_pools is not None
        lc_pool = active_mux_pools.write_pool(
            "sn_binding_lifecycle",
            timeout_seconds=resolved_settings.binding_transaction_timeout_seconds,
        )
        if binding_lifecycle is None:
            mux_binding_lifecycle = PostgresBindingLifecycle(
                lc_pool, timeout_seconds=resolved_settings.binding_transaction_timeout_seconds
            )
        if voice_retirements is None:
            mux_voice_retirements = PostgresVoiceRetirements(
                PostgresPublications(
                    lc_pool, timeout_seconds=resolved_settings.binding_transaction_timeout_seconds
                )
            )
        if voice_activations is None:
            mux_voice_activations = PostgresVoiceActivations(
                PostgresPublications(
                    lc_pool, timeout_seconds=resolved_settings.binding_transaction_timeout_seconds
                )
            )
    else:
        binding_lifecycle_runtime = (
            BindingLifecycleRuntime(resolved_settings)
            if binding_lifecycle is None
            and resolved_settings.binding_lifecycle_database_url is not None
            else None
        )

    def get_binding_lifecycle() -> BindingLifecycle | None:
        if binding_lifecycle is not None:
            return binding_lifecycle
        if is_mux:
            return mux_binding_lifecycle
        return binding_lifecycle_runtime.provider if binding_lifecycle_runtime is not None else None

    def get_voice_retirements() -> VoiceRetirements | None:
        if voice_retirements is not None:
            return voice_retirements
        if is_mux:
            return mux_voice_retirements
        return (
            binding_lifecycle_runtime.voice_retirements
            if binding_lifecycle_runtime is not None
            else None
        )

    def get_voice_activations() -> VoiceActivations | None:
        if voice_activations is not None:
            return voice_activations
        if is_mux:
            return mux_voice_activations
        return (
            binding_lifecycle_runtime.voice_activations
            if binding_lifecycle_runtime is not None
            else None
        )

    resolved_acoustic = (
        acoustic_inspection
        if acoustic_inspection is not None
        else (AcousticInspectionService(asset_service) if asset_service is not None else None)
    )

    def get_acoustic_inspection() -> AcousticInspectionService | None:
        return resolved_acoustic

    def _close_mux_resources() -> None:
        for closer in reversed(mux_closers):
            with contextlib.suppress(Exception):
                closer()
        if active_mux_pools is not None:
            active_mux_pools.close()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        nonlocal assembled_realtime_stream
        async with AsyncExitStack() as resources:
            if active_mux_pools is not None:
                resources.push_async_callback(run_in_threadpool, _close_mux_resources)
                await run_in_threadpool(active_mux_pools.verify_once)
            if speech is not None:
                resources.push_async_callback(run_in_threadpool, speech.close)
            if transcriptions is not None:
                resources.push_async_callback(run_in_threadpool, transcriptions.close)
            if realtime_runtime is not None:
                if is_mux:
                    if realtime_gateway_connection is not None:
                        (first, *peers), tls = realtime_gateway_connection
                        peer_clients = []
                        for peer in peers:
                            peer_clients.append(
                                await _open_realtime_gateway(
                                    resources, resolved_settings, peer, tls
                                )
                            )
                        assert mux_realtime_store is not None
                        assembled_realtime_stream = RealtimePublicStream(
                            store=mux_realtime_store,
                            deployment_id=realtime_runtime.deployment_id,
                            gateway=await _open_realtime_gateway(
                                resources,
                                resolved_settings,
                                first,
                                tls,
                                peer_clients=tuple(peer_clients),
                            ),
                        )
                else:
                    resources.push_async_callback(run_in_threadpool, realtime_runtime.close)
                    await run_in_threadpool(realtime_runtime.open)
                    if realtime_gateway_connection is not None:
                        (first, *peers), tls = realtime_gateway_connection
                        peer_clients = []
                        for peer in peers:
                            peer_clients.append(
                                await _open_realtime_gateway(
                                    resources, resolved_settings, peer, tls
                                )
                            )
                        assert realtime_runtime.store is not None
                        assembled_realtime_stream = RealtimePublicStream(
                            store=realtime_runtime.store,
                            deployment_id=realtime_runtime.deployment_id,
                            gateway=await _open_realtime_gateway(
                                resources,
                                resolved_settings,
                                first,
                                tls,
                                peer_clients=tuple(peer_clients),
                            ),
                        )
            if catalogue_runtime is not None:
                resources.push_async_callback(run_in_threadpool, catalogue_runtime.close)
                await run_in_threadpool(catalogue_runtime.open)
            if resource_pool_runtime is not None:
                resources.push_async_callback(run_in_threadpool, resource_pool_runtime.close)
                await run_in_threadpool(resource_pool_runtime.open)
            if binding_list_runtime is not None:
                resources.push_async_callback(run_in_threadpool, binding_list_runtime.close)
                await run_in_threadpool(binding_list_runtime.open)
            if audit_runtime is not None:
                resources.push_async_callback(run_in_threadpool, audit_runtime.close)
                await run_in_threadpool(audit_runtime.open)
            if quarantine_release_runtime is not None:
                resources.push_async_callback(run_in_threadpool, quarantine_release_runtime.close)
                await run_in_threadpool(quarantine_release_runtime.open)
            if model_instance_runtime is not None:
                resources.push_async_callback(run_in_threadpool, model_instance_runtime.close)
                await run_in_threadpool(model_instance_runtime.open)
            if workspace_writer_runtime is not None:
                resources.push_async_callback(run_in_threadpool, workspace_writer_runtime.close)
                await run_in_threadpool(workspace_writer_runtime.open)
            if pronunciation_runtime is not None:
                resources.push_async_callback(run_in_threadpool, pronunciation_runtime.close)
                await run_in_threadpool(pronunciation_runtime.open)
            if pronunciation_writer_runtime is not None:
                resources.push_async_callback(run_in_threadpool, pronunciation_writer_runtime.close)
                await run_in_threadpool(pronunciation_writer_runtime.open)
            if pronunciation_publisher_runtime is not None:
                resources.push_async_callback(
                    run_in_threadpool, pronunciation_publisher_runtime.close
                )
                await run_in_threadpool(pronunciation_publisher_runtime.open)
            if binding_defaults_runtime is not None:
                resources.push_async_callback(run_in_threadpool, binding_defaults_runtime.close)
                await run_in_threadpool(binding_defaults_runtime.open)
            if binding_runtime is not None:
                resources.push_async_callback(run_in_threadpool, binding_runtime.close)
                await run_in_threadpool(binding_runtime.open)
            if binding_admin_runtime is not None:
                resources.push_async_callback(run_in_threadpool, binding_admin_runtime.close)
                await run_in_threadpool(binding_admin_runtime.open)
            if binding_lifecycle_runtime is not None:
                resources.push_async_callback(run_in_threadpool, binding_lifecycle_runtime.close)
                await run_in_threadpool(binding_lifecycle_runtime.open)
            if job_runtime is not None:
                resources.push_async_callback(run_in_threadpool, job_runtime.close)
                await run_in_threadpool(job_runtime.open)
            if artifact_runtime is not None:
                resources.push_async_callback(run_in_threadpool, artifact_runtime.close)
                await run_in_threadpool(artifact_runtime.open)
            if profile_runtime is not None:
                resources.push_async_callback(run_in_threadpool, profile_runtime.close)
                await run_in_threadpool(profile_runtime.open)
            if mux_asset_startup is not None and asset_service is not None:
                await run_in_threadpool(mux_asset_startup)
                await run_in_threadpool(
                    asset_service.maintain, resolved_settings.asset_maintenance_batch_size
                )
            if runtime is not None:
                await run_in_threadpool(runtime.open)
                resources.push_async_callback(run_in_threadpool, runtime.close)
                # Replay a bounded original/ledger pass before accepting traffic.
                # Every subsequent read independently enforces persisted expiry.
                await run_in_threadpool(
                    runtime.service.maintain, resolved_settings.asset_maintenance_batch_size
                )
            yield

    app = _SpeechAPI(
        title="SpeechNexus operational, asset, workspace and draft API",
        version=__version__,
        description="Health, assets, workspace reads and immutable configuration drafts.",
        lifespan=lifespan,
    )
    app._binding_defaults_enabled = producer
    if resolved_settings.realtime_public_trusted_proxy_ips:
        app.add_middleware(
            RealtimeIngress, proxy_ips=resolved_settings.realtime_public_trusted_proxy_ips
        )
    app.add_middleware(
        AssetIngress,
        max_bytes=resolved_settings.asset_max_bytes,
        concurrent_uploads=resolved_settings.asset_upload_concurrency,
        receive_timeout_seconds=resolved_settings.asset_receive_timeout_seconds,
        is_enabled=lambda: asset_service is not None,
        allowed_hosts=resolved_settings.asset_allowed_hosts,
        allowed_origins=resolved_settings.asset_allowed_origins,
    )
    app.add_middleware(
        WorkspaceIngress,
        is_enabled=lambda: workspace_service is not None,
        allowed_hosts=resolved_settings.asset_allowed_hosts,
        allowed_origins=resolved_settings.asset_allowed_origins,
    )
    app.add_middleware(
        ProfileIngress,
        max_bytes=resolved_settings.profile_receive_max_bytes,
        concurrency=resolved_settings.profile_receive_concurrency,
        receive_timeout_seconds=resolved_settings.profile_receive_timeout_seconds,
        is_enabled=lambda: get_profiles() is not None,
        allowed_hosts=resolved_settings.asset_allowed_hosts,
        allowed_origins=resolved_settings.asset_allowed_origins,
    )
    app.add_middleware(
        BindingIngress,
        producer=producer,
        max_bytes=resolved_settings.binding_receive_max_bytes,
        concurrency=resolved_settings.binding_receive_concurrency,
        receive_timeout_seconds=resolved_settings.binding_receive_timeout_seconds,
        is_enabled=lambda: (
            get_bindings() is not None
            or get_binding_lifecycle() is not None
            or get_binding_summaries() is not None
        ),
        allowed_hosts=resolved_settings.asset_allowed_hosts,
        allowed_origins=resolved_settings.asset_allowed_origins,
    )
    # Request IDs wrap early ingress errors as well as route responses.
    app.add_middleware(
        PronunciationIngress,
        concurrency=resolved_settings.pronunciation_read_concurrency,
        is_enabled=lambda: get_pronunciations() is not None,
        allowed_hosts=resolved_settings.asset_allowed_hosts,
        allowed_origins=resolved_settings.asset_allowed_origins,
    )
    app.add_middleware(TelemetryObservationMiddleware, get_sink=get_telemetry_sink)
    app.add_middleware(RequestIdMiddleware)
    app.include_router(create_unimplemented_router())
    app.include_router(
        create_realtime_operation_router(
            get_realtime_stream,
            allowed_hosts=frozenset(resolved_settings.asset_allowed_hosts),
            allowed_origins=frozenset(resolved_settings.asset_allowed_origins),
        )
    )
    app.include_router(
        create_realtime_session_router(
            get_realtime_sessions,
            allowed_hosts=frozenset(resolved_settings.asset_allowed_hosts),
            allowed_origins=frozenset(resolved_settings.asset_allowed_origins),
        )
    )
    app.include_router(
        create_realtime_stream_router(
            get_realtime_stream,
            allowed_hosts=frozenset(resolved_settings.asset_allowed_hosts),
            allowed_origins=frozenset(resolved_settings.asset_allowed_origins),
            get_sessions=get_realtime_sessions,
            sdk_defaults=sdk_defaults,
        )
    )
    app.include_router(create_deletion_router(get_deletion_plans))
    app.include_router(create_asset_router(lambda: asset_service))
    app.include_router(create_artifact_router(get_artifacts))
    app.include_router(create_model_router(get_catalogue, capability_policy))
    app.include_router(create_voice_router(get_voices, get_voice_retirements))
    app.include_router(
        create_voice_drafts_router(
            get_voice_drafts,
            allowed_hosts=resolved_settings.asset_allowed_hosts,
            allowed_origins=resolved_settings.asset_allowed_origins,
        )
    )
    app.include_router(
        create_voice_publications_router(
            get_voice_publications,
            allowed_hosts=resolved_settings.asset_allowed_hosts,
            allowed_origins=resolved_settings.asset_allowed_origins,
        )
    )
    app.include_router(
        create_job_router(
            get_jobs,
            get_confirmation=get_job_confirmation,
            unavailable_detail=job_unavailable_detail,
            max_bytes=resolved_settings.job_receive_max_bytes,
            receive_timeout_seconds=resolved_settings.job_receive_timeout_seconds,
            event_heartbeat_seconds=resolved_settings.job_event_heartbeat_seconds,
            event_send_timeout_seconds=resolved_settings.job_event_send_timeout_seconds,
        )
    )
    app.include_router(create_speech_router(lambda: speech))
    app.include_router(create_transcription_router(lambda: transcriptions))
    app.include_router(create_workspace_router(lambda: workspace_service))
    app.include_router(create_resource_pool_router(get_resource_pools))
    app.include_router(create_model_binding_list_router(get_binding_summaries))
    app.include_router(create_audit_event_router(get_audit_events))
    app.include_router(create_model_instance_router(get_model_instances))
    app.include_router(create_profile_router(get_profiles))
    app.include_router(create_pronunciation_router(get_pronunciations))
    app.include_router(
        create_pronunciation_sets_router(
            get_pronunciation_sets,
            get_pronunciation_writer,
            get_pronunciation_publisher,
            max_bytes=resolved_settings.pronunciation_receive_max_bytes,
            receive_timeout_seconds=resolved_settings.pronunciation_receive_timeout_seconds,
        )
    )
    app.include_router(
        create_binding_router(
            get_bindings,
            get_admin_reader=get_binding_publication_facts,
            producer=producer,
        )
    )
    app.include_router(create_binding_lifecycle_router(get_binding_lifecycle))
    app.include_router(create_binding_evidence_router(get_binding_evidence))
    app.include_router(
        create_diagnostics_router(resolved_readiness, extra_checks=diagnostics_checks)
    )
    app.include_router(
        create_admin_observability_router(
            get_admin_observability,
            readiness=resolved_readiness,
        )
    )

    def get_voice_families() -> VoiceFamilyCatalogue | None:
        catalogue = get_voices()
        return catalogue if isinstance(catalogue, VoiceFamilyCatalogue) else None

    app.include_router(
        create_acoustic_voice_router(
            get_acoustic_inspection,
            get_voice_families,
            get_voice_activations,
            allowed_hosts=resolved_settings.asset_allowed_hosts,
            allowed_origins=resolved_settings.asset_allowed_origins,
        )
    )
    app.include_router(
        create_quarantine_release_router(
            get_quarantine_releases,
            max_bytes=resolved_settings.quarantine_release_receive_max_bytes,
            receive_timeout_seconds=resolved_settings.quarantine_release_receive_timeout_seconds,
        )
    )

    def allowed_methods(path: str, reported: str | None) -> dict[str, str]:
        methods = {item.strip().upper() for item in (reported or "").split(",") if item.strip()}
        methods.update(methods_for_path(app.router.routes, path))
        methods -= IMPLICIT_METHODS
        return {"Allow": ", ".join(sorted(methods))} if methods else {}

    @app.exception_handler(HTTPException)
    async def asset_http_error(request: Request, error: HTTPException) -> Response:
        path = request.scope["path"].removeprefix(request.scope.get("root_path", ""))
        if error.status_code == 405 and is_unimplemented_path(path):
            reported = (
                error.headers["Allow"] if error.headers and "Allow" in error.headers else None
            )
            headers = allowed_methods(path, reported)
            if path == JOB_PREFIX or path.startswith(JOB_PREFIX + "/"):
                return job_error(
                    "job_method_not_allowed", request.state.request_id, headers=headers
                )
            return method_not_allowed_error(request.state.request_id, headers)
        if (
            path.startswith("/v1/nexus/assets/") or path == "/v1/nexus/assets"
        ) and error.status_code in (404, 405):
            code = "asset_not_found" if error.status_code == 404 else "asset_method_not_allowed"
            headers = (
                {"Allow": error.headers["Allow"]}
                if error.headers and "Allow" in error.headers
                else {}
            )
            return asset_error(code, request.state.request_id, headers=headers)
        if (
            path == ARTIFACT_PREFIX or path.startswith(ARTIFACT_PREFIX + "/")
        ) and error.status_code in (404, 405):
            code = (
                "artifact_method_not_allowed" if error.status_code == 405 else "artifact_not_found"
            )
            headers = (
                {"Allow": error.headers["Allow"]}
                if error.headers and "Allow" in error.headers
                else {}
            )
            return artifact_error(code, request.state.request_id, headers=headers)
        if (
            path == WORKSPACE_PREFIX or path.startswith(WORKSPACE_PREFIX + "/")
        ) and error.status_code in (404, 405):
            code = (
                "workspace_not_found"
                if error.status_code == 404
                else "workspace_method_not_allowed"
            )
            reported = (
                error.headers["Allow"] if error.headers and "Allow" in error.headers else None
            )
            headers = allowed_methods(path, reported) if error.status_code == 405 else {}
            return workspace_error(code, request.state.request_id, headers=headers)
        if (path == JOB_PREFIX or path.startswith(JOB_PREFIX + "/")) and error.status_code in (
            404,
            405,
        ):
            code = "job_not_found" if error.status_code == 404 else "job_method_not_allowed"
            reported = (
                error.headers["Allow"] if error.headers and "Allow" in error.headers else None
            )
            headers = allowed_methods(path, reported) if error.status_code == 405 else {}
            return job_error(code, request.state.request_id, headers=headers)
        if path == SPEECH_PREFIX and error.status_code in (404, 405):
            headers = (
                {"Allow": error.headers["Allow"]}
                if error.headers and "Allow" in error.headers
                else {}
            )
            return speech_error(
                "speech_method_not_allowed",
                request.state.request_id,
                headers=headers,
            )
        if error.status_code == 405:
            reported = (
                error.headers["Allow"] if error.headers and "Allow" in error.headers else None
            )
            return method_not_allowed_error(
                request.state.request_id, allowed_methods(path, reported)
            )
        return await http_exception_handler(request, error)

    app.include_router(
        create_health_router(
            service_name=resolved_settings.service_name,
            version=__version__,
            readiness=resolved_readiness,
        )
    )
    app.state.settings = resolved_settings
    app.state.mux_pools = active_mux_pools
    app.state.profile_runtime = profile_runtime
    app.state.pronunciation_runtime = pronunciation_runtime
    app.state.pronunciation_writer_runtime = pronunciation_writer_runtime
    app.state.pronunciation_publisher_runtime = pronunciation_publisher_runtime
    app.state.catalogue_runtime = catalogue_runtime
    app.state.binding_runtime = binding_runtime
    app.state.binding_defaults_runtime = binding_defaults_runtime
    app.state.binding_admin_runtime = binding_admin_runtime
    app.state.job_runtime = job_runtime
    app.state.deletion_plans = get_deletion_plans()
    app.state.artifact_runtime = artifact_runtime
    app.state.speech = speech
    app.state.transcriptions = transcriptions
    require_request_abort_capture(app)
    assert_placeholder_ownership(app.router.routes)
    return app
