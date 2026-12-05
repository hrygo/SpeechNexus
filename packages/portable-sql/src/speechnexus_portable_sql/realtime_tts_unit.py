"""The append-only field surface for original realtime TTS unit intents."""

REALTIME_TTS_UNIT_TABLE = "gateway_realtime_tts_units"
REALTIME_TTS_TERMINAL_TABLE = "gateway_realtime_tts_unit_terminals"
REALTIME_TTS_RETIREMENT_TABLE = "gateway_realtime_tts_unit_retirements"
REALTIME_TTS_DELIVERY_TABLE = "gateway_realtime_tts_stream_deliveries"
REALTIME_TTS_UNIT_INSERT_COLUMNS = (
    "submit_intent_id",
    "text_seq",
    "stream_id",
    "stream_epoch",
    "request_id",
    "request_document",
    "request_digest",
    "policy_digest",
    "start_sample",
    "recorded_at_us",
)

INSERT_REALTIME_TTS_UNIT = (
    f"INSERT INTO {REALTIME_TTS_UNIT_TABLE} ({', '.join(REALTIME_TTS_UNIT_INSERT_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in REALTIME_TTS_UNIT_INSERT_COLUMNS)})"
)
