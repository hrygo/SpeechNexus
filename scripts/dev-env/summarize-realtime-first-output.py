#!/usr/bin/env python3
"""Read a declared duplex window and timestamped API/Gateway logs, offline."""

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_READY = "realtime_duplex_ready"
_ASR = "realtime_asr_first_preview"
_TTS = "realtime_tts_first_pcm"
_OBSERVATION = re.compile(rf"\b({_READY}|{_ASR}|{_TTS}) (\{{.*\}})\s*$")
_LANES = {
    "asr": (_ASR, "asr_preview_submit_intent_id", "preview_samples"),
    "tts": (_TTS, "tts_submit_intent_id", "frame_samples"),
}


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a nonempty identifier or timestamp")
    return value


def _utc(value: object) -> datetime:
    stamp = datetime.fromisoformat(_text(value))
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("Window, trial and observation timestamps must be UTC")
    return stamp


def _original(row: dict[str, Any]) -> tuple[str, str, int]:
    epoch = row["stream_epoch"]
    if type(epoch) is not int or epoch < 1:
        raise ValueError("Invalid admitted stream epoch")
    return _text(row["operation_id"]), _text(row["attempt_id"]), epoch


def _latency(
    rows: list[dict[str, Any]],
    expected_submit: str,
    sample_count: str,
    *,
    session_id: str | None = None,
) -> tuple[int | None, str]:
    if len(rows) > 1:
        raise ValueError("Multiple first-output observations for the same admitted stream")
    if not rows:
        return None, "missing_sample"
    (row,) = rows
    if row["submit_intent_id"] != expected_submit or (
        session_id is not None and row["session_id"] != session_id
    ):
        return None, "identity_mismatch"
    duration, count = row["latency_ns"], row[sample_count]
    if row["outcome"] == "no_confirmed_write" and duration is None and count == 0:
        return None, "no_confirmed_write"
    if (
        row["outcome"] != "written"
        or type(duration) is not int
        or duration < 0
        or type(count) is not int
        or count <= 0
    ):
        raise ValueError("Invalid first-output observation")
    return duration, "written"


def _distribution(values: list[int], failures: Counter[str], total: int) -> dict[str, Any]:
    values.sort()
    rank = (95 * len(values) + 99) // 100
    return {
        "sample_count": len(values),
        "p95_ms": values[rank - 1] / 1_000_000 if rank else None,
        "failure_rate": failures.total() / total,
        "failures": dict(sorted(failures.items())),
    }


def summarize(window: dict[str, Any], paths: list[Path]) -> dict[str, Any]:
    deployment = _text(window["deployment_id"])
    start, end = _utc(window["window_start"]), _utc(window["window_end"])
    if start >= end or not window["trials"]:
        raise ValueError("Provide a nonempty UTC window and all declared trials")

    trial_ids: set[str] = set()
    sessions: set[str] = set()
    trials: list[tuple[str | None, str | None]] = []
    for row in window["trials"]:
        trial_id = _text(row["trial_id"])
        if trial_id in trial_ids or not start <= _utc(row["started_at"]) < end:
            raise ValueError("Duplicate trial or launch outside the declared window")
        trial_ids.add(trial_id)
        session = row["session_id"]
        failure = row.get("failure")
        if failure not in (None, "rejected", "timeout", "connection_error"):
            raise ValueError("Invalid client failure reason")
        if session is not None:
            session = _text(session)
            if session in sessions:
                raise ValueError("Use a fresh duplex session for each trial")
            sessions.add(session)
        trials.append((session, failure))

    ready: dict[str, dict[str, Any]] = {}
    admitted_streams: set[tuple[str, str, int]] = set()
    observations: dict[tuple[str, tuple[str, str, int]], list[dict[str, Any]]] = defaultdict(list)
    for path in paths:
        with path.open(encoding="utf-8") as log:
            for line in log:
                match = _OBSERVATION.search(line)
                if match is None or not start <= _utc(line.split(maxsplit=1)[0]) < end:
                    continue
                marker, payload = match.groups()
                row = json.loads(payload)
                if marker == _READY:
                    session = row["session_id"]
                    if session in sessions:
                        original = _original(row)
                        if (
                            session in ready
                            or original in admitted_streams
                            or row["deployment_id"] != deployment
                        ):
                            raise ValueError(
                                "Duplicate or wrong-deployment duplex ready observation"
                            )
                        ready[session] = row
                        admitted_streams.add(original)
                elif marker == _TTS or row["segment_seq"] == 0:
                    observations[marker, _original(row)].append(row)

    durations: dict[str, list[int]] = {lane: [] for lane in _LANES}
    failures: dict[str, Counter[str]] = {lane: Counter() for lane in _LANES}
    paired = 0
    for session, client_failure in trials:
        if session is None or session not in ready:
            reason = client_failure or ("missing_session" if session is None else "missing_ready")
            for counts in failures.values():
                counts[reason] += 1
            continue
        admitted = ready[session]
        original = _original(admitted)
        writes = 0
        for lane, (marker, submit_key, count_key) in _LANES.items():
            submit = admitted[submit_key]
            if lane == "asr" and submit is None:
                failures[lane]["missing_preview_stage"] += 1
                continue
            duration, outcome = _latency(
                observations[marker, original],
                _text(submit),
                count_key,
                session_id=session if lane == "asr" else None,
            )
            if duration is not None:
                durations[lane].append(duration)
                writes += 1
            else:
                reason = (
                    client_failure if outcome == "missing_sample" and client_failure else outcome
                )
                failures[lane][reason] += 1
        paired += writes == len(_LANES)

    total = len(trials)
    return {
        "deployment_id": deployment,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "trial_count": total,
        "paired_writes": paired,
        **{lane: _distribution(durations[lane], failures[lane], total) for lane in _LANES},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("window", type=Path, help="JSON window and client trial ledger")
    parser.add_argument("logs", nargs="+", type=Path, help="API and Gateway logs with UTC prefixes")
    args = parser.parse_args()
    try:
        report = summarize(json.loads(args.window.read_text(encoding="utf-8")), args.logs)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"Invalid first-output evidence: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0 if report["paired_writes"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
