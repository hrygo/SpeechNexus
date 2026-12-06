"""Compatibility entry point for restored Speech Artifact deletions."""

from speechnexus_backend.speech.infrastructure.restore_content_deletion import main as main

if __name__ == "__main__":
    raise SystemExit(main())
