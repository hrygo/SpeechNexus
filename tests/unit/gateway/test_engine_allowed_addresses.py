"""The engine hop address must be one the deployment declared, or startup fails.

The gateway's endpoint file names the host it dials. Before this check any value in that
file was accepted, so a Pod IP written by hand (or a stale render) silently re-pointed
the engine path while every health surface stayed green. The allowlist is one function,
consulted at the object every adapter builds, and its refusal names the value, the
permitted set and the variable an operator can use to declare a new address -- an exit
that does not depend on this process running.

Mutations that must turn it red:

- admitting any address (dropping the check): the Pod-IP case then constructs and fails;
- ignoring the declaration (comparing against the loopback literals twice): the declared
  cluster-IP case then refuses and fails;
- silently accepting a non-string: the object case then raises the wrong reason.
"""

from __future__ import annotations

import pytest

from speechnexus_gateway.infrastructure.private_engine_endpoint import (
    ENGINE_ALLOWED_ADDRESSES_ENV,
    PrivateEngineEndpoint,
    allowed_engine_addresses,
    require_allowed_engine_address,
)

BINDING = "mbrev-0123456789abcdef0123456789abcdef"


def _endpoint(address: str) -> PrivateEngineEndpoint:
    return PrivateEngineEndpoint(
        address=address,
        port=18190,
        served_model="qwen3-asr-1.7b",
        binding_revision_id=BINDING,
        bearer_token="synthetic-token-0001",
    )


def test_an_undeclared_deployment_may_only_use_the_loopback_hop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENGINE_ALLOWED_ADDRESSES_ENV, raising=False)

    assert allowed_engine_addresses() == frozenset({"127.0.0.1", "::1"})
    require_allowed_engine_address("127.0.0.1")
    with pytest.raises(ValueError) as caught:
        require_allowed_engine_address("10.42.7.9")

    assert "10.42.7.9" in str(caught.value)
    assert "127.0.0.1" in str(caught.value)


def test_a_pod_ip_in_the_endpoint_file_refuses_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENGINE_ALLOWED_ADDRESSES_ENV, raising=False)

    with pytest.raises(ValueError) as caught:
        _endpoint("10.42.7.9")

    message = str(caught.value)
    assert "10.42.7.9" in message
    assert ENGINE_ALLOWED_ADDRESSES_ENV in message


def test_a_declared_address_is_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENGINE_ALLOWED_ADDRESSES_ENV, "127.0.0.1,10.43.25.107")

    endpoint = _endpoint("10.43.25.107")

    assert endpoint.base_url == "http://10.43.25.107:18190"
    with pytest.raises(ValueError):
        _endpoint("10.42.7.9")


def test_the_declaration_is_the_only_definition_point(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENGINE_ALLOWED_ADDRESSES_ENV, " 10.43.25.107 , ")

    assert allowed_engine_addresses() == frozenset({"10.43.25.107"})
    with pytest.raises(ValueError):
        require_allowed_engine_address("127.0.0.1")


def test_a_non_string_address_is_refused_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENGINE_ALLOWED_ADDRESSES_ENV, raising=False)

    with pytest.raises(ValueError) as caught:
        require_allowed_engine_address(10_422_709)

    assert "10422709" in str(caught.value)
