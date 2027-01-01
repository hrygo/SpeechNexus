"""Security and routing regression tests for the nginx entrypoint's upstream configuration."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/web/19-configure-upstreams.envsh"
NGINX_TEMPLATES = (
    ROOT / "deploy/web/nginx.conf",
    ROOT / "deploy/cluster/app-plane/workbench-nginx.conf.template",
)
_HTTPS = "https:" + "//"
_HTTP = "http:" + "//"
VALID = {
    "WEB_SPEECH_UPSTREAM": _HTTPS + "speech.example:443",
    "WEB_WORKBENCH_UPSTREAM": _HTTP + "workbench:8000",
    "WEB_DNS_RESOLVER": "127.0.0.11",
}


def configure(changes: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("WEB_")}
    env.update(VALID)
    env.update(changes)
    return subprocess.run(
        [
            "sh",
            "-c",
            '. "$1" && printf "%s\\n%s\\n%s\\n%s\\n" '
            '"$WEB_SPEECH_HOST" "$WEB_REALTIME_UPSTREAM" '
            '"$WEB_REALTIME_HOST" "$WEB_WORKBENCH_HOST"',
            "sh",
            str(SCRIPT),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


def test_valid_upstreams_default_realtime_to_speech_when_unset() -> None:
    result = configure({})
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "speech.example",
        _HTTPS + "speech.example:443",
        "speech.example",
        "workbench",
    ]


def test_dedicated_realtime_upstream_exports_independent_host() -> None:
    rt_origin = _HTTPS + "realtime-gateway.example:8443"
    result = configure({"WEB_REALTIME_UPSTREAM": rt_origin})
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "speech.example",
        rt_origin,
        "realtime-gateway.example",
        "workbench",
    ]


@pytest.mark.parametrize(
    ("variable", "base_value"),
    [
        *list(VALID.items()),
        ("WEB_REALTIME_UPSTREAM", _HTTPS + "realtime.example:443"),
    ],
)
@pytest.mark.parametrize("suffix", ["\n; proxy_ssl_verify off; #", "\n"])
def test_multiline_and_trailing_newline_are_rejected(
    variable: str, base_value: str, suffix: str
) -> None:
    result = configure({variable: base_value + suffix})
    assert result.returncode != 0
    assert f"invalid {variable}" in result.stderr


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("WEB_SPEECH_UPSTREAM", _HTTPS + "speech.example:65536"),
        ("WEB_REALTIME_UPSTREAM", _HTTPS + "realtime.example:65536"),
        ("WEB_REALTIME_UPSTREAM", _HTTP + "-realtime:8000"),
        ("WEB_WORKBENCH_UPSTREAM", _HTTP + "-host:8000"),
        ("WEB_DNS_RESOLVER", "127.0.0.256"),
    ],
)
def test_invalid_configuration_is_rejected(variable: str, value: str) -> None:
    result = configure({variable: value})
    assert result.returncode != 0
    assert f"invalid {variable}" in result.stderr


def test_nginx_templates_split_exact_realtime_ws_from_speech_rest_prefix() -> None:
    for template in NGINX_TEMPLATES:
        content = template.read_text(encoding="utf-8")
        assert "location = /v1/realtime {" in content, template
        assert "location /v1/realtime {" not in content, template
        assert "${WEB_REALTIME_UPSTREAM}" in content, template
        assert "${WEB_REALTIME_HOST}" in content, template
        assert "location /v1/ {" in content, template
        assert "${WEB_SPEECH_UPSTREAM}" in content, template


def test_gateway_lane_catalog_routes_credentials_and_validation_edges(tmp_path: Path) -> None:
    from speechnexus_backend.speech.application.gateway_lane_catalog import (
        GatewayLaneCatalog,
        RealtimeStreamLane,
        RealtimeStreamRouteSpec,
    )

    with pytest.raises(ValueError, match="either 'origin' or non-empty 'routes'"):
        RealtimeStreamLane()
    with pytest.raises(ValueError, match="either 'origin' or non-empty 'routes'"):
        RealtimeStreamLane(
            origin=_HTTPS + "rt.internal:8443",
            routes=(
                RealtimeStreamRouteSpec(
                    gateway_id="gw_1",
                    host_node_id="node_1",
                    origin=_HTTPS + "rt.internal:8443",
                ),
            ),
        )
    with pytest.raises(ValueError, match="at least one lane"):
        GatewayLaneCatalog()

    # Placement-pinned routes with per-route credentials do not require shared credential.
    routed = GatewayLaneCatalog.from_mapping(
        {
            "realtime_stream": {
                "routes": [
                    {
                        "gateway_id": "gw_alpha",
                        "host_node_id": "node_alpha",
                        "origin": _HTTPS + "rt-a.internal:8443",
                        "credential": "secret-token-alpha-0123456789",
                    },
                    {
                        "gateway_id": "gw_beta",
                        "host_node_id": "node_beta",
                        "origin": _HTTP + "rt-b.internal:8080",
                        "credential": "secret-token-beta-0123456789",
                    },
                ]
            }
        },
        allow_plaintext_origin=_HTTP + "rt-b.internal:8080",
    )
    assert routed.requires_shared_component_credential is False
    assert routed.realtime_stream is not None
    assert len(routed.realtime_stream.routes) == 2

    # Missing credential on one route requires shared component credential.
    shared_needed = GatewayLaneCatalog.from_mapping(
        {
            "realtime_stream": {
                "routes": [
                    {
                        "gateway_id": "gw_alpha",
                        "host_node_id": "node_alpha",
                        "origin": _HTTPS + "rt-a.internal:8443",
                    }
                ]
            }
        }
    )
    assert shared_needed.requires_shared_component_credential is True

    # Duplicate placement or destination origin is rejected.
    with pytest.raises(ValueError, match="distinct"):
        GatewayLaneCatalog.from_mapping(
            {
                "realtime_stream": {
                    "routes": [
                        {
                            "gateway_id": "gw_alpha",
                            "host_node_id": "node_alpha",
                            "origin": _HTTPS + "rt-a.internal:8443",
                        },
                        {
                            "gateway_id": "gw_alpha",
                            "host_node_id": "node_alpha",
                            "origin": _HTTPS + "rt-b.internal:8443",
                        },
                    ]
                }
            }
        )

    # Validation edge cases on malformed mappings and JSON files.
    bad_cases: tuple[dict[str, object], ...] = (
        {"unknown_lane": {}},
        {"asr_file": {"origin": 123}},
        {"tts_file": {"extra": True}},
        {"tts_file": {"origin": 123}},
        {"tts_file": {"origin": _HTTPS + "tts.internal:8443", "shared_realtime_slot": "yes"}},
        {"realtime_stream": "not-an-object"},
        {"realtime_stream": {"origin": 123}},
        {"realtime_stream": {"routes": []}},
        {"realtime_stream": {"routes": [{"gateway_id": "gw_1"}]}},
        {
            "realtime_stream": {
                "routes": [
                    {
                        "gateway_id": "gw_1",
                        "host_node_id": "node_1",
                        "origin": _HTTPS + "rt.internal:8443",
                        "credential": " padded-invalid ",
                    }
                ]
            }
        },
        {"realtime_stream": {"invalid_key": 1}},
    )
    for bad_mapping in bad_cases:
        with pytest.raises(ValueError):
            GatewayLaneCatalog.from_mapping(bad_mapping)

    dup_file = tmp_path / "dup.json"
    dup_file.write_text(
        '{"asr_file":{"origin":"'
        + _HTTPS
        + 'a.internal:443"},"asr_file":{"origin":"'
        + _HTTPS
        + 'b.internal:443"}}',
        encoding="utf-8",
    )
    dup_file.chmod(0o600)
    with pytest.raises(ValueError, match="duplicate JSON keys"):
        GatewayLaneCatalog.from_file(dup_file)

    nan_file = tmp_path / "nan.json"
    nan_file.write_text('{"asr_file":{"origin":NaN}}', encoding="utf-8")
    nan_file.chmod(0o600)
    with pytest.raises(ValueError, match="non-finite"):
        GatewayLaneCatalog.from_file(nan_file)

    empty_file = tmp_path / "empty.json"
    empty_file.write_text("", encoding="utf-8")
    empty_file.chmod(0o600)
    with pytest.raises(ValueError, match="non-empty"):
        GatewayLaneCatalog.from_file(empty_file)

    with pytest.raises(ValueError, match="cannot read"):
        GatewayLaneCatalog.from_file(tmp_path / "missing.json")
