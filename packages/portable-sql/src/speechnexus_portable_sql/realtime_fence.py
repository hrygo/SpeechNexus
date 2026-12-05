"""Shared lock for realtime close acceptance and gateway submit creation."""

QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX = "speech-qualification-"
QUALIFICATION_REALTIME_PROBE_TEXT = "SpeechNexus realtime synthesis qualification probe."
QUALIFICATION_REALTIME_SAMPLE_RATE_HZ = 24_000
QUALIFICATION_REALTIME_TERMINAL_EVENTS = {
    "full_pcm": "stream.text.finish",
    "cancel_after_first_pcm": "stream.text.commit",
}

LOCK_ADMISSION_ATTEMPT = (
    "SELECT operation_id FROM admission_attempts "
    "WHERE operation_id = ? AND attempt_id = ? FOR UPDATE"
)
