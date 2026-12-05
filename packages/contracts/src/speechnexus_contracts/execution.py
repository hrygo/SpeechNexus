"""Generated from contracts/bindings.json; do not edit."""

from typing import Any, Literal, overload

from . import execution_models as models
from .validation import validate_profile


@overload
def parse(name: Literal["SubmitExecutionRequest"], value: Any) -> models.SubmitExecutionRequest: ...


@overload
def parse(
    name: Literal["SubmitExecutionResponse"], value: Any
) -> models.SubmitExecutionResponse: ...


@overload
def parse(
    name: Literal["ExecutionStatusResponse"], value: Any
) -> models.ExecutionStatusResponse: ...


@overload
def parse(
    name: Literal["ExecutionRecoveryStatusResponse"], value: Any
) -> models.ExecutionRecoveryStatusResponse: ...


@overload
def parse(name: Literal["AbortExecutionRequest"], value: Any) -> models.AbortExecutionRequest: ...


@overload
def parse(
    name: Literal["GatewayFencingBarrierRequest"], value: Any
) -> models.GatewayFencingBarrierRequest: ...


@overload
def parse(
    name: Literal["GatewayFencingBarrierResponse"], value: Any
) -> models.GatewayFencingBarrierResponse: ...


@overload
def parse(
    name: Literal["ExecutionControlErrorResponse"], value: Any
) -> models.ExecutionControlErrorResponse: ...


@overload
def parse(name: Literal["DrainInstanceRequest"], value: Any) -> models.DrainInstanceRequest: ...


@overload
def parse(name: Literal["DrainInstanceResponse"], value: Any) -> models.DrainInstanceResponse: ...


@overload
def parse(name: Literal["ExecutionStagingResult"], value: Any) -> models.ExecutionStagingResult: ...


@overload
def parse(
    name: Literal["ExecutionStagingResultResponse"], value: Any
) -> models.ExecutionStagingResultResponse: ...


@overload
def parse(name: Literal["ExecutionAudioMetadata"], value: Any) -> models.ExecutionAudioMetadata: ...


@overload
def parse(
    name: Literal["ExecutionAudioStagingResult"], value: Any
) -> models.ExecutionAudioStagingResult: ...


@overload
def parse(
    name: Literal["ExecutionAudioStagingResultResponse"], value: Any
) -> models.ExecutionAudioStagingResultResponse: ...


@overload
def parse(
    name: Literal["TtsConfigurationEvidence"], value: Any
) -> models.TtsConfigurationEvidence: ...


@overload
def parse(
    name: Literal["AsrReadinessObservation"], value: Any
) -> models.AsrReadinessObservation: ...


@overload
def parse(
    name: Literal["TtsReadinessObservation"], value: Any
) -> models.TtsReadinessObservation: ...


@overload
def parse(
    name: Literal["RealtimeReadinessObservation"], value: Any
) -> models.RealtimeReadinessObservation: ...


def parse(name: str, value: Any) -> Any:
    return validate_profile("execution", name, value)
