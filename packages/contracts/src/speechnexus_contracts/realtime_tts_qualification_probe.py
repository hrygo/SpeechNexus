"""Generated from contracts/bindings.json; do not edit."""

from typing import Any, Literal, cast

from . import realtime_tts_qualification_probe_models as models
from .validation import validate_profile


def parse(
    name: Literal["RealtimeTtsQualificationAuthorization"], value: Any
) -> models.RealtimeTtsQualificationAuthorization:
    return cast(
        models.RealtimeTtsQualificationAuthorization,
        validate_profile("realtime_tts_qualification_probe", name, value),
    )
