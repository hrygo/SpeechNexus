"""WS-2 Slice S3.1 integration verification: ``realtime-gateway`` composition split,
``sn_realtime_mux`` (``2 + 2 + 2 = 6``) 1-query preflight, ``GatewayLaneCatalog`` origin
enforcement, zero held DB connections during PCM streaming, and ``speech-api`` rolling
restart isolation (Epic #342 / O-UPSTREAM).
"""

from __future__ import annotations

import base64
import errno
import ipaddress
import json
import os
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib.resources import files
from pathlib import Path
from socket import SO_REUSEADDR, SOL_SOCKET, socket
from struct import pack
from typing import Any, cast

import httpx
import psycopg
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import AnyHttpUrl, SecretStr
from speechnexus_contracts.realtime import parse as parse_session
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from starlette.applications import Starlette
from tests.integration import test_realtime_session_admission_pg as admission
from tests.integration import test_realtime_sessions_http_pg as catalogue
from tests.integration.test_gateway_submit_http import TOKEN
from tests.integration.test_realtime_public_stream_pg import (
    _FINAL,
    _REVIEWED,
    _command,
    _event,
    _native_gateway,
    _release_closed_session,
    _scripted_native,
    _serve_tls,
)
from tests.integration.test_realtime_session_admission_pg import (
    AdmissionDatabase,
    ClosurePorts,
)
from tests.integration.test_realtime_session_admission_pg import closure_ports as closure_ports
from tests.integration.test_realtime_session_admission_pg import database as database
from tests.integration.test_realtime_session_admission_pg import (
    realtime_gateway_app_factory as realtime_gateway_app_factory,
)
from tests.integration.test_realtime_session_assembly_pg import _recipe, _settings
from tests.integration.test_realtime_sessions_pg import Database
from tests.support.runtime_controller_tls import TLSFiles
from websockets.exceptions import ConnectionClosedOK
from websockets.sync.client import connect
from websockets.typing import Origin

from speechnexus_backend.composition.app import create_app as create_speech_api_app
from speechnexus_backend.composition.realtime_gateway import (
    create_app as create_realtime_gateway_app,
)
from speechnexus_backend.main import resolve_app_factory
from speechnexus_backend.runtimes.batch_privilege_verifier import (
    FORBIDDEN_MUX_ROLES,
    BatchPrivilegeError,
    RealtimeMultiplexedPools,
    TableGrantSpec,
    load_role_grants_manifest,
)
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.gateway_lane_catalog import GatewayLaneCatalog
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    realtime_session_grants,
)
from speechnexus_gateway.application.realtime_asr_processing import RealtimeAsrProcessorFactory
from speechnexus_gateway.domain.submission import ExecutionState

pytestmark = [pytest.mark.integration]

_HTTPS = "https:" + "//"
_HTTP = "http:" + "//"
_CLUSTER_ROLE_LOCK_ID = 7342012
_CARRIER_SECRET = "sn_s31_rt_mux_secret_01"
_PCM_CHUNK = pack("<h", 640) * 2400


def _self_signed_tls_files(directory: Path, *, address: str = "127.0.0.1") -> TLSFiles:
    """Generate a strict RFC 5280 self-signed loopback TLS pair without external openssl flags."""
    directory.mkdir(parents=True, exist_ok=True)
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic-split-plane")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(private_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(private_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address))]),
            critical=False,
        )
        .sign(private_key, hashes.SHA256())
    )
    certificate_path = directory / "certificate.pem"
    key_path = directory / "key.pem"
    certificate_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    return TLSFiles(certificate_path, key_path)


def _require_pg_dsn() -> str:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure SPEECHNEXUS_TEST_DATABASE_URL; skip is not evidence")
    return url


def _apply_role_spec_sql(
    conn: psycopg.Connection[Any],
    schema: str,
    role_name: str,
    tables: Any,
) -> None:
    conn.execute(
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
            sql.Identifier(schema), sql.Identifier(role_name)
        )
    )
    for qualified, spec in tables:
        assert isinstance(spec, TableGrantSpec)
        _decl_schema, table_name = qualified.split(".", 1)
        rel = sql.SQL("{}.{}").format(sql.Identifier(schema), sql.Identifier(table_name))
        target = sql.Identifier(role_name)
        if spec.select == ("*",):
            conn.execute(sql.SQL("GRANT SELECT ON TABLE {} TO {}").format(rel, target))
        elif spec.select:
            cols = sql.SQL(", ").join(sql.Identifier(c) for c in spec.select)
            conn.execute(sql.SQL("GRANT SELECT ({}) ON TABLE {} TO {}").format(cols, rel, target))
        if spec.insert == ("*",):
            conn.execute(sql.SQL("GRANT INSERT ON TABLE {} TO {}").format(rel, target))
        elif spec.insert:
            cols = sql.SQL(", ").join(sql.Identifier(c) for c in spec.insert)
            conn.execute(sql.SQL("GRANT INSERT ({}) ON TABLE {} TO {}").format(cols, rel, target))
        if spec.update:
            cols = sql.SQL(", ").join(sql.Identifier(c) for c in spec.update)
            conn.execute(sql.SQL("GRANT UPDATE ({}) ON TABLE {} TO {}").format(cols, rel, target))
        if spec.delete:
            conn.execute(sql.SQL("GRANT DELETE ON TABLE {} TO {}").format(rel, target))


@dataclass(frozen=True, slots=True)
class _IsolatedRealtimeMuxCluster:
    admin_dsn: str
    db_name: str
    carrier_role: str
    carrier_dsn: str


@pytest.fixture(scope="module")
def realtime_mux_cluster() -> Iterator[_IsolatedRealtimeMuxCluster]:
    base_admin_dsn = _require_pg_dsn()
    token = uuid.uuid4().hex[:8]
    db_name = f"sn_s31_rtmux_{token}"
    carrier_role = f"sn_realtime_mux_{token}"

    base_info = conninfo_to_dict(base_admin_dsn)
    control_conn = psycopg.connect(base_admin_dsn, autocommit=True)
    control_conn.execute("SELECT pg_advisory_lock(%s)", (_CLUSTER_ROLE_LOCK_ID,))

    created_roles: list[str] = []
    db_admin: psycopg.Connection[Any] | None = None
    try:
        control_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        ephemeral_admin_dsn = make_conninfo("", **{**base_info, "dbname": db_name})

        sa_engine = create_engine(
            "postgresql+psycopg:" + "//",
            creator=lambda: psycopg.connect(ephemeral_admin_dsn),
            poolclass=NullPool,
            hide_parameters=True,
        )
        alembic_cfg = Config()
        alembic_cfg.set_main_option(
            "script_location",
            str(files("speechnexus_backend.speech.infrastructure").joinpath("migrations")),
        )
        alembic_cfg.attributes["schema"] = "speech"
        try:
            with sa_engine.connect() as migration_conn:
                alembic_cfg.attributes["connection"] = migration_conn
                command.upgrade(alembic_cfg, "head")
        finally:
            sa_engine.dispose()

        manifest = load_role_grants_manifest()
        db_admin = psycopg.connect(ephemeral_admin_dsn, autocommit=True)
        db_admin.execute(
            sql.SQL("REVOKE CREATE, TEMPORARY ON DATABASE {} FROM PUBLIC").format(
                sql.Identifier(db_name)
            )
        )
        db_admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")

        db_admin.execute(
            sql.SQL(
                "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD {}"
            ).format(sql.Identifier(carrier_role), sql.Literal(_CARRIER_SECRET))
        )
        created_roles.append(carrier_role)
        db_admin.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(db_name), sql.Identifier(carrier_role)
            )
        )

        allowed_rt_roles = manifest.carrier_memberships["sn_realtime_mux"]
        assert allowed_rt_roles == frozenset({"sn_realtime_cleanup", "sn_realtime_session"})

        for role_name in sorted(allowed_rt_roles | {"sn_api"} | FORBIDDEN_MUX_ROLES):
            exists = db_admin.execute(
                "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s", (role_name,)
            ).fetchone()
            if exists is None:
                db_admin.execute(
                    sql.SQL(
                        "CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT"
                    ).format(sql.Identifier(role_name))
                )
                created_roles.append(role_name)
            _apply_role_spec_sql(
                db_admin,
                "speech",
                role_name,
                manifest.roles[role_name].items(),
            )

        for role_name in sorted(allowed_rt_roles):
            db_admin.execute(
                sql.SQL("GRANT {} TO {}").format(
                    sql.Identifier(role_name), sql.Identifier(carrier_role)
                )
            )

        carrier_dsn = make_conninfo(
            "",
            **{
                **base_info,
                "dbname": db_name,
                "user": carrier_role,
                "password": _CARRIER_SECRET,
            },
        )
        yield _IsolatedRealtimeMuxCluster(
            admin_dsn=ephemeral_admin_dsn,
            db_name=db_name,
            carrier_role=carrier_role,
            carrier_dsn=carrier_dsn,
        )
    finally:
        if db_admin is not None:
            db_admin.close()
        control_conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
        )
        for role_name in reversed(created_roles):
            control_conn.execute(
                sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name))
            )
        control_conn.execute("SELECT pg_advisory_unlock(%s)", (_CLUSTER_ROLE_LOCK_ID,))
        control_conn.close()


def _write_private_json(path: Path, payload: object, *, mode: int = 0o600) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(mode)
    return path


def test_gateway_lane_catalog_origin_safety_and_process_role_routing(tmp_path: Path) -> None:
    # 1. Process role routing table (main.py)
    assert (
        resolve_app_factory("api")
        == resolve_app_factory("speech-api")
        == "speechnexus_backend.composition.transcription_runtime:create_app_from_env"
    )
    assert (
        resolve_app_factory("realtime-gateway")
        == "speechnexus_backend.composition.realtime_gateway:create_app_from_env"
    )
    assert (
        resolve_app_factory("workbench-api")
        == "speechnexus_backend.workbench.runtime:create_app_from_env"
    )

    # 2. Any lane in GatewayLaneCatalog with non-loopback plain HTTP without opt-in fails startup.
    for lane_name, lane_payload in (
        ("asr_file", {"origin": _HTTP + "gateway-asr.internal:8010"}),
        ("tts_file", {"origin": _HTTP + "gateway-tts.internal:8010", "shared_realtime_slot": True}),
        ("realtime_stream", {"origin": _HTTP + "gateway-rt.internal:8010"}),
    ):
        bad_file = _write_private_json(
            tmp_path / f"bad-{lane_name}.json",
            {lane_name: lane_payload},
        )
        with pytest.raises(ValueError, match="plain HTTP is allowed only for loopback"):
            GatewayLaneCatalog.from_file(bad_file, allow_plaintext_origin="")

    # 3. Group/world-readable catalog file is refused.
    world_readable = _write_private_json(
        tmp_path / "world-readable.json",
        {"asr_file": {"origin": _HTTP + "127.0.0.1:8010"}},
        mode=0o644,
    )
    with pytest.raises(ValueError, match="0600 or stricter"):
        GatewayLaneCatalog.from_file(world_readable)

    # 4. Multi-lane catalog with comma-separated opted-in origins wires Settings cleanly.
    asr_origin = _HTTP + "gateway-asr.internal:8010"
    tts_origin = _HTTP + "gateway-tts.internal:8020"
    rt_origin = _HTTPS + "gateway-rt.internal:8443"
    valid_file = _write_private_json(
        tmp_path / "lane-catalog.json",
        {
            "asr_file": {"origin": asr_origin},
            "tts_file": {"origin": tts_origin, "shared_realtime_slot": True},
            "realtime_stream": {"origin": rt_origin},
        },
    )
    settings = Settings(
        process_role="speech-api",
        database_url=SecretStr("postgresql:" + "//u:p@127.0.0.1:5432/sn"),
        object_storage_endpoint=AnyHttpUrl(_HTTP + "127.0.0.1:9000"),
        object_storage_healthcheck_url=AnyHttpUrl(_HTTP + "127.0.0.1:9000/health"),
        object_storage_bucket="speechnexus-test",
        gateway_lane_catalog_file=valid_file,
        execution_gateway_allow_plaintext_origin=f"{asr_origin},{tts_origin}",
        execution_gateway_component_credential=SecretStr("c" * 32),
    )
    assert settings.process_role == "api"
    assert str(settings.file_asr_gateway_url).rstrip("/") == asr_origin
    assert str(settings.file_tts_gateway_url).rstrip("/") == tts_origin
    assert settings.effective_speech_shared_tts_slot_enabled is True

    # 5. Cross-role mux DSN guards: speech-api rejects realtime_mux_database_url;
    #    realtime-gateway rejects api_mux_database_url.
    with pytest.raises(
        ValueError, match="SPEECHNEXUS_REALTIME_MUX_DATABASE_URL is only consumed by"
    ):
        create_speech_api_app(
            settings=settings.model_copy(
                update={
                    "realtime_mux_database_url": SecretStr(
                        "postgresql:" + "//u:p@127.0.0.1:5432/sn"
                    )
                }
            )
        )
    rt_settings = Settings(
        process_role="realtime-gateway",
        realtime_mux_database_url=SecretStr("postgresql:" + "//u:p@127.0.0.1:5432/sn"),
    )
    assert (
        rt_settings.read_mux_pool_max_size,
        rt_settings.write_mux_pool_max_size,
        rt_settings.time_probe_pool_max_size,
    ) == (2, 2, 2)
    with pytest.raises(ValueError, match="SPEECHNEXUS_API_MUX_DATABASE_URL is not consumed"):
        create_realtime_gateway_app(
            settings=rt_settings.model_copy(
                update={
                    "api_mux_database_url": SecretStr("postgresql:" + "//u:p@127.0.0.1:5432/sn")
                }
            )
        )


def test_realtime_mux_carrier_preflight_single_query_and_pool_bounds_on_live_pg(
    realtime_mux_cluster: _IsolatedRealtimeMuxCluster,
) -> None:
    # 1. Direct business table read as sn_realtime_mux without SET LOCAL ROLE fails with 42501.
    with psycopg.connect(realtime_mux_cluster.carrier_dsn, autocommit=True) as raw_carrier:
        with pytest.raises(psycopg.errors.InsufficientPrivilege) as exc_info:
            raw_carrier.execute("SELECT count(*) FROM speech.speech_realtime_sessions")
        assert exc_info.value.sqlstate == "42501"

    rt_settings = Settings(
        process_role="realtime-gateway",
        db_pool_mode="multiplexed",
        realtime_mux_database_url=SecretStr(realtime_mux_cluster.carrier_dsn),
        database_schema="speech",
    )

    # 2. Granting sn_api or sn_quarantine_release to sn_realtime_mux blocks startup in 1 query.
    for forbidden_role in ("sn_api", "sn_quarantine_release"):
        with psycopg.connect(realtime_mux_cluster.admin_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("GRANT {} TO {}").format(
                    sql.Identifier(forbidden_role),
                    sql.Identifier(realtime_mux_cluster.carrier_role),
                )
            )
            try:
                contaminated_app = create_realtime_gateway_app(settings=rt_settings)
                with (
                    pytest.raises(
                        BatchPrivilegeError,
                        match=f"REVOKE {forbidden_role} FROM {realtime_mux_cluster.carrier_role};",
                    ),
                    TestClient(contaminated_app),
                ):
                    pass
            finally:
                admin.execute(
                    sql.SQL("REVOKE {} FROM {}").format(
                        sql.Identifier(forbidden_role),
                        sql.Identifier(realtime_mux_cluster.carrier_role),
                    )
                )

    # 3. Clean startup runs 1 batch preflight query, caps pools at 2+2+2=6, serves /livez & /readyz.
    clean_app = create_realtime_gateway_app(settings=rt_settings)
    with (
        psycopg.connect(realtime_mux_cluster.admin_dsn, autocommit=True) as monitor,
        TestClient(clean_app, base_url=_HTTP + "localhost") as client,
    ):
        pools: RealtimeMultiplexedPools = clean_app.state.mux_pools
        assert pools is not None
        assert pools.preflight_query_count == 1
        assert pools.pool_max_sizes == (2, 2, 2)
        assert sum(pools.pool_max_sizes) == 6

        for endpoint in ("/livez", "/healthz", "/readyz"):
            resp = client.get(endpoint)
            assert resp.status_code == 200, (endpoint, resp.text)

        row = monitor.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND usename = %s",
            (realtime_mux_cluster.db_name, realtime_mux_cluster.carrier_role),
        ).fetchone()
        assert row is not None and 1 <= int(row[0]) <= 6

    with psycopg.connect(realtime_mux_cluster.admin_dsn, autocommit=True) as monitor_after:
        after = monitor_after.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND usename = %s",
            (realtime_mux_cluster.db_name, realtime_mux_cluster.carrier_role),
        ).fetchone()
        assert after is not None and int(after[0]) == 0


@pytest.fixture
def admission_database(database: Database, monkeypatch: pytest.MonkeyPatch) -> AdmissionDatabase:
    review = tuple(stage for stage in admission._STAGE_PINS if stage.stage_role == "asr_review")
    monkeypatch.setattr(admission, "_STAGE_PINS", review)
    monkeypatch.setattr(
        admission,
        "_seed_reviewed_catalogue",
        partial(catalogue._seed_reviewed_catalogue, stage_roles=("asr_review",)),
    )
    seed: Callable[[Database], AdmissionDatabase] = cast(
        Any, admission.admission_database
    ).__wrapped__
    return seed(database)


class _RestartableTlsServer:
    """Manage a live TLS uvicorn server bound to a fixed port so speech-api can restart in-place."""

    def __init__(
        self,
        make_app: Callable[[str], Starlette],
        tls: TLSFiles,
    ) -> None:
        self._make_app = make_app
        self._tls = tls
        self._port: int | None = None
        self._listener: socket | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._server: uvicorn.Server | None = None
        self._future: Any = None
        self.app: Starlette | None = None

    @property
    def origin(self) -> str:
        assert self._port is not None
        return f"{_HTTPS}127.0.0.1:{self._port}"

    def start(self) -> str:
        listener = socket()
        listener.setsockopt(SOL_SOCKET, SO_REUSEADDR, 1)
        if self._port is not None:
            bound = False
            for _ in range(10):
                try:
                    listener.bind(("127.0.0.1", self._port))
                    bound = True
                    break
                except OSError as exc:
                    if exc.errno != errno.EADDRINUSE:
                        listener.close()
                        raise
                    time.sleep(0.02)
            if not bound:
                listener.bind(("127.0.0.1", 0))
                self._port = listener.getsockname()[1]
        else:
            listener.bind(("127.0.0.1", 0))
            self._port = listener.getsockname()[1]
        listener.listen(16)
        self._listener = listener
        origin = self.origin
        built_app = self._make_app(origin)
        self.app = built_app
        server = uvicorn.Server(
            uvicorn.Config(
                built_app,
                ssl_certfile=str(self._tls.certificate),
                ssl_keyfile=str(self._tls.key),
                ws="websockets-sansio",
                access_log=False,
                log_level="error",
                timeout_graceful_shutdown=2,
            )
        )
        executor = ThreadPoolExecutor(1)
        future = executor.submit(server.run, sockets=[listener])
        deadline = time.monotonic() + 5
        while not server.started and not future.done() and time.monotonic() < deadline:
            time.sleep(0.01)
        if future.done():
            future.result()
        assert server.started, "TLS server failed to start"
        self._server = server
        self._executor = executor
        self._future = future
        return origin

    def stop(self) -> None:
        if self._server is not None and self._future is not None:
            self._server.should_exit = True
            self._future.result(timeout=10)
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None
        self._server = None
        self._future = None


@contextmanager
def _split_plane_servers(
    *,
    api_settings: Settings,
    rt_gw_settings: Settings,
    exec_gateway_app: FastAPI,
    tls: TLSFiles,
) -> Iterator[tuple[_RestartableTlsServer, _RestartableTlsServer, httpx.Client]]:
    with _serve_tls(lambda _origin: exec_gateway_app, tls) as exec_upstream:
        # Start realtime-gateway first so we know both browser/public origins.
        rt_holder: dict[str, _RestartableTlsServer] = {}
        api_holder: dict[str, _RestartableTlsServer] = {}

        def make_rt_gw(rt_origin: str) -> Starlette:
            allowed_origins = (
                (rt_origin, api_holder["srv"].origin)
                if "srv" in api_holder and api_holder["srv"]._port is not None
                else (rt_origin,)
            )
            return create_realtime_gateway_app(
                settings=rt_gw_settings.model_copy(
                    update={
                        "asset_allowed_hosts": ("127.0.0.1",),
                        "asset_allowed_origins": allowed_origins,
                        "realtime_gateway_base_url": AnyHttpUrl(exec_upstream),
                        "execution_gateway_component_credential": SecretStr(TOKEN),
                        "realtime_gateway_ca_file": tls.certificate,
                    }
                )
            )

        def make_speech_api(api_origin: str) -> Starlette:
            return create_speech_api_app(
                settings=api_settings.model_copy(
                    update={
                        "asset_allowed_hosts": ("127.0.0.1",),
                        "asset_allowed_origins": (api_origin, rt_holder["srv"].origin),
                        "execution_gateway_base_url": AnyHttpUrl(exec_upstream),
                        "execution_gateway_component_credential": SecretStr(TOKEN),
                        "realtime_gateway_ca_file": tls.certificate,
                    }
                )
            )

        rt_srv = _RestartableTlsServer(make_rt_gw, tls)
        rt_holder["srv"] = rt_srv
        api_srv = _RestartableTlsServer(make_speech_api, tls)
        api_holder["srv"] = api_srv
        rt_srv.start()
        try:
            api_srv.start()
            with httpx.Client(
                base_url=api_srv.origin,
                verify=tls.client_context(),
                trust_env=False,
                timeout=5,
                limits=httpx.Limits(max_keepalive_connections=0),
                headers={"Connection": "close"},
            ) as api_client:
                yield api_srv, rt_srv, api_client
        finally:
            api_srv.stop()
            rt_srv.stop()


def test_realtime_websocket_holds_zero_db_connections_and_survives_speech_api_restart(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    test_dsn = _require_pg_dsn()
    db_wrap = admission_database
    database = db_wrap.database
    recipe = tmp_path / "split-review-recipe.json"
    now = db_wrap.now
    _recipe(recipe, now, now + timedelta(minutes=5))

    # Provision distinct DB roles for speech-api vs realtime-gateway to measure exact
    # pg_stat_activity separation during active WebSocket streaming.
    api_role = f"{database.role}_s31_api"
    rt_role = f"{database.role}_s31_rtgw"
    role_pw = "synthetic-s31-split-role-pw"
    for r_name in (api_role, rt_role):
        database.admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
                sql.Identifier(r_name), sql.Literal(role_pw)
            )
        )
        for grant in realtime_session_grants(database.schema, r_name):
            database.admin.execute(grant)

    try:
        api_dsn = make_conninfo(test_dsn, user=api_role, password=role_pw)
        rt_dsn = make_conninfo(test_dsn, user=rt_role, password=role_pw)
        api_base_settings = _settings(database, api_dsn, recipe)
        rt_gw_base_settings = _settings(database, rt_dsn, recipe).model_copy(
            update={
                "process_role": "realtime-gateway",
                "service_name": "speechnexus-realtime-gateway",
            }
        )

        tls = _self_signed_tls_files(tmp_path / "split-plane-pki")
        with (
            _scripted_native(db_wrap, tmp_path) as (endpoint, finish, native_requests),
            _split_plane_servers(
                api_settings=api_base_settings,
                rt_gw_settings=rt_gw_base_settings,
                exec_gateway_app=_native_gateway(
                    realtime_gateway_app_factory, endpoint, monkeypatch
                ),
                tls=tls,
            ) as (api_srv, rt_srv, api_client),
        ):
            # 1. Create session via POST /v1/realtime/sessions on speech-api.
            create_resp = api_client.post(
                catalogue._PATH,
                headers={"Idempotency-Key": "s31-split-session-create"},
                json={
                    "profile": catalogue._PROFILE,
                    "modalities": ["asr"],
                    "models": {"asr": catalogue._BINDING},
                },
            )
            assert create_resp.status_code == 201, create_resp.text
            session = dict(parse_session("RealtimeSession", create_resp.json()))
            assert session["status"] == "created"

            # 2. Connect WebSocket to the SEPARATE realtime-gateway process!
            ws_url = rt_srv.origin.replace(_HTTPS, "wss:" + "//", 1) + str(
                session["connection_url"]
            )
            ws_origin = Origin(rt_srv.origin)
            with connect(ws_url, origin=ws_origin, ssl=tls.client_context(), proxy=None) as ws:
                created_ev = _event(ws, "session.created")
                ready_ev = _event(ws, "nexus.session.ready")
                assert created_ev["session"]["id"] == ready_ev["session_id"] == session["id"]

                # Stream initial PCM frame before restarting speech-api.
                _command(
                    ws,
                    "input_audio_buffer.append",
                    "s31-append-1",
                    audio=base64.b64encode(_PCM_CHUNK).decode("ascii"),
                )
                assert _event(ws, "nexus.input.ack")["accepted_through_sample"] == 2400
                _command(ws, "input_audio_buffer.clear", "s31-clear-1")
                _event(ws, "input_audio_buffer.cleared")
                assert _event(ws, "nexus.input.ack")["accepted_through_sample"] == 2400

                # 3. Verify 0 active DB connections held by realtime-gateway during streaming.
                active_rt_tx = database.admin.execute(
                    "SELECT count(*) AS cnt FROM pg_stat_activity "
                    "WHERE usename = %s AND state <> 'idle'",
                    (rt_role,),
                ).fetchone()
                assert active_rt_tx is not None and int(active_rt_tx["cnt"]) == 0

                # 4. Completely STOP speech-api (simulating rolling deployment / pod restart)!
                api_srv.stop()

                # While speech-api is completely DOWN, continue streaming PCM over realtime-gateway!
                _command(
                    ws,
                    "input_audio_buffer.append",
                    "s31-append-during-api-outage",
                    audio=base64.b64encode(_REVIEWED).decode("ascii"),
                )
                assert _event(ws, "nexus.input.ack")["accepted_through_sample"] == 4800

                # Still 0 DB transactions held on realtime-gateway during active PCM streaming.
                active_during_outage = database.admin.execute(
                    "SELECT count(*) AS cnt FROM pg_stat_activity "
                    "WHERE usename = %s AND state <> 'idle'",
                    (rt_role,),
                ).fetchone()
                assert active_during_outage is not None and int(active_during_outage["cnt"]) == 0

                # Commit audio buffer while speech-api is down -> native ASR runs uninterrupted.
                _command(ws, "input_audio_buffer.commit", "s31-commit-during-outage")
                committed_ev = _event(ws, "input_audio_buffer.committed")
                segment_ev = _event(ws, "nexus.transcription.segment_closed")
                assert _event(ws, "nexus.input.ack")["accepted_through_sample"] == 4800
                preview_ev = _event(ws, "nexus.transcription.hypothesis")
                assert preview_ev["text"] == _FINAL
                assert segment_ev["item_id"] == committed_ev["item_id"]

                # 5. Restart speech-api and verify REST control plane works.
                restarted_origin = api_srv.start()
                api_client.base_url = httpx.URL(restarted_origin)
                finish.set()
                completed_ev = _event(ws, "conversation.item.input_audio_transcription.completed")
                assert completed_ev["transcript"] == _FINAL

                session_path = f"{catalogue._PATH}/{session['id']}"
                status_resp = api_client.get(session_path)
                assert status_resp.status_code == 200, status_resp.text
                assert status_resp.json()["status"] == "active"

                # 6. Drain session cleanly via REST on restarted speech-api and verify WS close.
                cancel_resp = api_client.post(
                    f"{session_path}/cancellations",
                    headers={"Idempotency-Key": "s31-split-drain"},
                    json={"mode": "drain"},
                )
                assert cancel_resp.status_code == 202, cancel_resp.text
                [submit] = db_wrap.rows("submit_intents")
                [pin] = db_wrap.rows("speech_realtime_session_connections")
                _release_closed_session(
                    db_wrap,
                    closure_ports,
                    session_id=str(session["id"]),
                    submit_intent_id=submit["submit_intent_id"],
                    expected=ExecutionState.SUCCEEDED,
                )
                done_ev = _event(ws, "nexus.operation.done")
                closed_ev = _event(ws, "nexus.session.closed")
                assert done_ev["operation_id"] == pin["operation_id"]
                assert done_ev["status"] == "succeeded"
                assert done_ev["seq"] < closed_ev["seq"]
                with pytest.raises(ConnectionClosedOK):
                    ws.recv(timeout=5)

            final_session = api_client.get(session_path).json()
            assert final_session["status"] == "closed"
            assert final_session["cleanup_state"] == "complete"
            assert len(native_requests) == 1
    finally:
        for r_name in (rt_role, api_role):
            database.admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(r_name)))
            database.admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(r_name)))
