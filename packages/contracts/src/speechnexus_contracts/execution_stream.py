"""Generated from contracts/bindings.json; do not edit."""

from typing import Any, Literal, cast

from . import execution_stream_models as models
from .validation import validate_profile


def parse(
    name: Literal["ExecutionStreamControlEvent"], value: Any
) -> models.ExecutionStreamControlEvent:
    return cast(
        models.ExecutionStreamControlEvent, validate_profile("execution_stream", name, value)
    )
