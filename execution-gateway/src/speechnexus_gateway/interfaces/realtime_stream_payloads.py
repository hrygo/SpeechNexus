"""Translate internal stream controls to their gateway claim identities."""

from speechnexus_contracts.execution_stream import parse
from speechnexus_contracts.execution_stream_models import StreamOpen
from speechnexus_contracts.validation import ContractValidationError

from speechnexus_gateway.domain.realtime_stream import RealtimeStreamIdentity
from speechnexus_gateway.domain.submission import InvalidExecutionRequestError


def realtime_stream_open_identity(value: object) -> RealtimeStreamIdentity:
    try:
        event = parse("ExecutionStreamControlEvent", value)
    except ContractValidationError:
        raise InvalidExecutionRequestError("invalid execution stream event") from None
    if (
        event["type"] != "stream.open"
        or event["input_kind"] != "pcm"
        or event.get("output") is not None
    ):
        raise InvalidExecutionRequestError("the ASR stream requires a PCM input open event")
    return stream_open_identity(event)


def stream_open_identity(event: StreamOpen) -> RealtimeStreamIdentity:
    return RealtimeStreamIdentity(
        submit_intent_id=event["submit_intent_id"],
        operation_id=event["operation_id"],
        attempt_id=event["attempt_id"],
        stream_id=event["stream_id"],
        stream_epoch=event["stream_epoch"],
        fencing_token=event["fencing_token"],
    )
