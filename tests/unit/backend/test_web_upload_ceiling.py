"""The front end must not refuse uploads the public contract admits.

The workbench UI posts `/v1/nexus/assets` through its own nginx. nginx defaults
`client_max_body_size` to 1 MB, which is *below* the 4 MiB the upload contract
admit: a normal one-minute recording then fails at the proxy with a bare
`413 Request Entity Too Large` and no JSON error, which is #1354's "the entry is
there but cannot be used" symptom. The template therefore raises the limit to the
API's own ingress budget (`asset_max_bytes + 16 KiB` for multipart framing).

This is the one place that keeps the two ceilings honest: if the API cap is raised
without the template (or the template is lowered), an upload the contract admits is
refused by the proxy again, so the assertion is red rather than a mystery 413.
"""

from __future__ import annotations

import re

from speechnexus_backend.runtimes.settings import Settings

TEMPLATE = (
    __import__("pathlib").Path(__file__).resolve().parents[3]
    / "deploy/cluster/app-plane/workbench-nginx.conf.template"
)

# The API bounds the whole request at the asset cap plus multipart framing; the proxy
# budget must cover that same request or it refuses before the API sees it.
MULTIPART_FRAMING_BYTES = 16 * 1024

_UNITS = {"k": 1024, "m": 1024**2}


def proxy_upload_ceiling() -> int:
    text = TEMPLATE.read_text(encoding="utf-8")
    match = re.search(r"(?m)^\s*client_max_body_size\s+(\d+)([km]?)\s*;", text)
    assert match is not None, "the front-end template declares no client_max_body_size"
    value, unit = match.groups()
    return int(value) * _UNITS.get(unit, 1)


def test_the_front_end_admits_the_api_upload_budget() -> None:
    api_budget = Settings.model_fields["asset_max_bytes"].default + MULTIPART_FRAMING_BYTES

    assert proxy_upload_ceiling() >= api_budget, (
        f"the front end admits {proxy_upload_ceiling()} bytes but the API accepts up to "
        f"{api_budget}; uploads the contract admits would be refused by nginx"
    )


def test_the_front_end_is_not_widened_far_past_the_api_budget() -> None:
    # A proxy ceiling far above the API's is not a second policy, but it would buffer
    # bodies the API is going to refuse: keep it within one asset of the budget.
    api_budget = Settings.model_fields["asset_max_bytes"].default + MULTIPART_FRAMING_BYTES

    assert proxy_upload_ceiling() <= api_budget + Settings.model_fields["asset_max_bytes"].default
