"""Standalone ASGI composition root for ``realtime-gateway`` (WS-2 S3.1 / Epic #342).

Separates public ``/v1/realtime`` WebSocket streaming from the ``speech-api`` HTTP/REST
control plane so rolling ``speech-api`` never interrupts active duplex/ASR/TTS streams.
Backed by ``sn_realtime_mux`` (``2 + 2 + 2 = 6`` physical connections, holding only
``sn_realtime_session`` / ``sn_realtime_cleanup``). Every handshake admission and
boundary interval persistence executes as a short scoped transaction and immediately
returns its connection to the pool, leaving **0** database connections held during
active PCM streaming.
"""

from __future__ import annotations

import ssl
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI
from pydantic import AnyHttpUrl
from starlette.concurrency import run_in_threadpool

from speechnexus_backend import __version__
from speechnexus_backend.composition.realtime_session_runtime import (
    RealtimeSessionRuntime,
    realtime_asr_sdk_defaults,
    realtime_sessions_enabled,
)
from speechnexus_backend.runtimes.batch_privilege_verifier import RealtimeMultiplexedPools
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.gateway_lane_catalog import (
    GATEWAY_LANE_CATALOG_KEY,
)
from speechnexus_backend.speech.application.readiness import ReadinessProbe, ReadinessService
from speechnexus_backend.speech.application.realtime_public_stream import RealtimePublicStream
from speechnexus_backend.speech.application.realtime_sessions import RealtimeSessions
from speechnexus_backend.speech.domain.gateway_origin import (
    gateway_origin,
    require_safe_gateway_origin,
)
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)
from speechnexus_backend.speech.infrastructure.gateway_realtime_stream import (
    GatewayRealtimeStreamClient,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool
from speechnexus_backend.speech.infrastructure.readiness import PostgresReadinessProbe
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
from speechnexus_backend.speech.interfaces.http.health import create_health_router
from speechnexus_backend.speech.interfaces.http.middleware import RequestIdMiddleware
from speechnexus_backend.speech.interfaces.http.realtime_ingress import RealtimeIngress
from speechnexus_backend.speech.interfaces.http.realtime_stream import create_realtime_stream_router
from speechnexus_backend.speech.interfaces.http.schemas import HealthResponse


class _PooledPostgresReadinessProbe:
    """Readiness probe borrowing from ``RealtimeMultiplexedPools.time_probe_pool``."""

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


def _resolve_realtime_routes(
    settings: Settings,
    targets: tuple[tuple[str, str], ...],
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
        gateway_id=gateway_id,
        host_node_id=host_node_id,
        origin=canonical,
        credential=credential,
    )
    return (route,), realtime_gateway_tls(settings.realtime_gateway_ca_file)


async def _open_realtime_gateway_client(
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
    ssl_ctx = tls if route.origin.startswith("https://") else None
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
    realtime_sessions: RealtimeSessions | None = None,
    realtime_public_stream: RealtimePublicStream | None = None,
    mux_pools: RealtimeMultiplexedPools | None = None,
) -> FastAPI:
    """Create the standalone ``realtime-gateway`` ASGI application."""
    resolved_settings = settings or Settings(process_role="realtime-gateway")
    if resolved_settings.process_role != "realtime-gateway":
        raise ValueError(
            "realtime-gateway composition root requires SPEECHNEXUS_PROCESS_ROLE=realtime-gateway"
        )
    if resolved_settings.api_mux_database_url is not None:
        raise ValueError(
            "SPEECHNEXUS_API_MUX_DATABASE_URL is not consumed by realtime-gateway; "
            "configure SPEECHNEXUS_REALTIME_MUX_DATABASE_URL"
        )

    is_mux = resolved_settings.db_pool_mode == "multiplexed"
    sdk_defaults = realtime_asr_sdk_defaults(resolved_settings)

    active_mux_pools: RealtimeMultiplexedPools | None = (
        (mux_pools or RealtimeMultiplexedPools.from_settings(resolved_settings)) if is_mux else None
    )

    runtime_settings = (
        resolved_settings.model_copy(
            update={"realtime_session_database_url": resolved_settings.realtime_mux_database_url}
        )
        if is_mux
        and resolved_settings.realtime_session_database_url is None
        and realtime_sessions_enabled(resolved_settings)
        else resolved_settings
    )
    realtime_runtime = (
        RealtimeSessionRuntime(runtime_settings)
        if realtime_sessions_enabled(resolved_settings)
        and (realtime_sessions is None or realtime_public_stream is None)
        else None
    )
    gateway_connection = (
        _resolve_realtime_routes(resolved_settings, realtime_runtime.gateway_targets)
        if realtime_runtime is not None and realtime_public_stream is None
        else None
    )

    assembled_stream: RealtimePublicStream | None = None
    mux_store: PostgresRealtimeSessions | None = None
    mux_sessions: RealtimeSessions | None = None
    if is_mux and realtime_runtime is not None:
        assert active_mux_pools is not None
        max_rt_cmd_bytes = 65_536
        rt_write_pool = active_mux_pools.write_pool(
            "sn_realtime_session",
            timeout_seconds=resolved_settings.realtime_session_transaction_timeout_seconds,
        )
        rt_read_pool = active_mux_pools.read_pool(
            "sn_realtime_session",
            timeout_seconds=resolved_settings.realtime_session_transaction_timeout_seconds,
        )
        mux_store = PostgresRealtimeSessions(
            rt_write_pool,
            realtime_runtime._resolve,
            check_workspace=realtime_runtime._policy.check_workspace,
            timeout_seconds=resolved_settings.realtime_session_transaction_timeout_seconds,
            prepare_connection=PostgresRealtimeAdmissionPlanner(
                realtime_runtime._recipes, max_command_bytes=max_rt_cmd_bytes
            ),
            max_command_bytes=max_rt_cmd_bytes,
            shared_tts_slot=resolved_settings.effective_speech_shared_tts_slot_enabled,
            read_pool=rt_read_pool,
        )
        mux_sessions = RealtimeSessions(
            mux_store,
            deployment_id=realtime_runtime.deployment_id,
            default_workspace_id=resolved_settings.capability_default_workspace_id,
        )

    def get_realtime_sessions() -> RealtimeSessions | None:
        if realtime_sessions is not None:
            return realtime_sessions
        if is_mux:
            return mux_sessions
        return realtime_runtime.sessions if realtime_runtime is not None else None

    def get_realtime_stream() -> RealtimePublicStream | None:
        if realtime_public_stream is not None:
            return realtime_public_stream
        if is_mux and mux_store is not None:
            return assembled_stream
        if realtime_runtime is not None and realtime_runtime.store is not None:
            return assembled_stream
        return None

    if readiness is not None:
        resolved_readiness = readiness
    else:
        probe_dsn = (
            resolved_settings.realtime_session_database_url or resolved_settings.database_url
        )
        pg_probe: ReadinessProbe = (
            _PooledPostgresReadinessProbe(
                active_mux_pools.time_probe_pool,
                timeout_seconds=resolved_settings.readiness_timeout_seconds,
            )
            if active_mux_pools is not None
            else PostgresReadinessProbe(
                probe_dsn.get_secret_value(),
                timeout_seconds=resolved_settings.readiness_timeout_seconds,
            )
        )
        resolved_readiness = ReadinessService(
            [pg_probe], timeout_seconds=resolved_settings.readiness_timeout_seconds
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal assembled_stream
        async with AsyncExitStack() as resources:
            if active_mux_pools is not None:
                resources.push_async_callback(run_in_threadpool, active_mux_pools.close)
                await run_in_threadpool(active_mux_pools.verify_once)
            if realtime_runtime is not None:
                if is_mux:
                    if gateway_connection is not None:
                        (first, *peers), tls = gateway_connection
                        peer_clients = []
                        for peer in peers:
                            peer_clients.append(
                                await _open_realtime_gateway_client(
                                    resources, resolved_settings, peer, tls
                                )
                            )
                        assert mux_store is not None
                        assembled_stream = RealtimePublicStream(
                            store=mux_store,
                            deployment_id=realtime_runtime.deployment_id,
                            gateway=await _open_realtime_gateway_client(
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
                    if gateway_connection is not None:
                        (first, *peers), tls = gateway_connection
                        peer_clients = []
                        for peer in peers:
                            peer_clients.append(
                                await _open_realtime_gateway_client(
                                    resources, resolved_settings, peer, tls
                                )
                            )
                        assert realtime_runtime.store is not None
                        assembled_stream = RealtimePublicStream(
                            store=realtime_runtime.store,
                            deployment_id=realtime_runtime.deployment_id,
                            gateway=await _open_realtime_gateway_client(
                                resources,
                                resolved_settings,
                                first,
                                tls,
                                peer_clients=tuple(peer_clients),
                            ),
                        )
            yield

    service_label = (
        "speechnexus-realtime-gateway"
        if resolved_settings.service_name == "speechnexus-api"
        else resolved_settings.service_name
    )
    app = FastAPI(
        title="SpeechNexus realtime WebSocket gateway",
        version=__version__,
        description="Dedicated WebSocket ingress (/v1/realtime) isolated from speech-api.",
        lifespan=lifespan,
    )
    if resolved_settings.realtime_public_trusted_proxy_ips:
        app.add_middleware(
            RealtimeIngress,
            proxy_ips=resolved_settings.realtime_public_trusted_proxy_ips,
        )
    app.add_middleware(RequestIdMiddleware)
    app.include_router(
        create_realtime_stream_router(
            get_realtime_stream,
            allowed_hosts=frozenset(resolved_settings.asset_allowed_hosts),
            allowed_origins=frozenset(resolved_settings.asset_allowed_origins),
            get_sessions=get_realtime_sessions,
            sdk_defaults=sdk_defaults,
        )
    )
    app.include_router(
        create_health_router(
            service_name=service_label,
            version=__version__,
            readiness=resolved_readiness,
        )
    )

    @app.get("/livez", response_model=HealthResponse, tags=["operations"])
    async def livez() -> HealthResponse:
        return HealthResponse(service=service_label, version=__version__)

    app.state.settings = resolved_settings
    app.state.mux_pools = active_mux_pools
    return app


def create_app_from_env() -> FastAPI:
    """Create the ``realtime-gateway`` ASGI app from process environment."""
    settings = Settings()
    return create_app(settings=settings)


__all__ = ["create_app", "create_app_from_env"]
