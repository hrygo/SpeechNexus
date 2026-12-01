"""`transcription: disabled` must be readable as a wiring gap, not a missing feature.

The capability vocabulary is closed to three words (`available`/`disabled`/`unavailable`,
`contracts/workbench-openapi.yaml`), so the *reason* cannot ride on the response. It has to
be in the log an operator reads, and it has to name the exact keys that would turn the
capability on -- otherwise "disabled" is indistinguishable from "the product cannot do
this", which is precisely what #1354 misread.

This constructs the runtime app without any I/O (the ledger is lazy), so the assertion
runs without a database: deleting the warning turns it red.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import SecretStr

from speechnexus_backend.workbench.runtime import create_runtime_app
from speechnexus_backend.workbench.runtime_settings import WorkbenchSettings

KEYS = (
    "SPEECHNEXUS_WORKBENCH_SPEECH_BASE_URL",
    "SPEECHNEXUS_WORKBENCH_OBJECT_ENDPOINT",
    "SPEECHNEXUS_WORKBENCH_OBJECT_BUCKET",
    "SPEECHNEXUS_WORKBENCH_OBJECT_ACCESS_KEY",
    "SPEECHNEXUS_WORKBENCH_OBJECT_SECRET_KEY",
)


def _settings(**overrides: object) -> WorkbenchSettings:
    values: dict[str, object] = {
        "database_url": SecretStr("postgresql://synthetic:synthetic@127.0.0.1:1/workbench"),
        "database_schema": "workbench",
        "workspace_id": "workspace-synthetic",
        "deployment_id": "deployment-synthetic",
        "cursor_key": SecretStr("synthetic-cursor-key-0123456789abcdef"),
    }
    values.update(overrides)
    return WorkbenchSettings(**values)  # type: ignore[arg-type]


def _messages(caplog: Any) -> list[str]:
    return [record.getMessage() for record in caplog.records]


def test_an_unconfigured_zone_names_the_keys_in_the_log(caplog: Any) -> None:
    caplog.set_level(logging.WARNING, logger="speechnexus_backend.workbench.runtime")

    create_runtime_app(_settings())

    joined = " ".join(_messages(caplog))
    for key in KEYS:
        assert key in joined, key
    assert "disabled" in joined


def test_a_configured_zone_says_nothing_about_a_wiring_gap(caplog: Any) -> None:
    caplog.set_level(logging.WARNING, logger="speechnexus_backend.workbench.runtime")

    create_runtime_app(
        _settings(
            speech_base_url="http://127.0.0.1:59999",
            object_endpoint="http://127.0.0.1:59998",
            object_bucket="synthetic-capability-bucket",
            object_access_key=SecretStr("synthetic-access"),
            object_secret_key=SecretStr("synthetic-object-secret"),
        )
    )

    assert not any("saved-asset zone is unconfigured" in message for message in _messages(caplog))
