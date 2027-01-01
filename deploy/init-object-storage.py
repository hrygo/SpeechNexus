"""Create, enable versioning, and configure 72h staging lifecycle for object buckets.

The Job dispatcher reads gateway staging results from its own bucket, so that
bucket is versioned here as well; otherwise a non-default staging bucket would
only fail after the worker claimed a Job. Workbench export attempts stage
intermediate archives under ``staging/exports/<id>/attempt-<n>``, backed by a
72h (3-day) bucket lifecycle expiration rule so crashed workers never strand
orphan staging objects.
"""

from __future__ import annotations

import os

from minio import Minio
from minio.commonconfig import ENABLED, Filter
from minio.lifecycleconfig import Expiration, LifecycleConfig, Rule
from minio.versioningconfig import VersioningConfig

DEFAULT_STAGING_PREFIX = "staging/exports/"
DEFAULT_STAGING_TTL_HOURS = 72


def _staging_lifecycle_config() -> LifecycleConfig:
    prefix = os.environ.get("MINIO_STAGING_EXPORTS_PREFIX", DEFAULT_STAGING_PREFIX).strip()
    if not prefix or not prefix.endswith("/"):
        raise ValueError("MINIO_STAGING_EXPORTS_PREFIX must end with '/'")
    ttl_hours = int(os.environ.get("MINIO_STAGING_EXPORTS_TTL_HOURS", DEFAULT_STAGING_TTL_HOURS))
    if ttl_hours < 24 or ttl_hours % 24 != 0:
        raise ValueError("MINIO_STAGING_EXPORTS_TTL_HOURS must be a positive multiple of 24")
    return LifecycleConfig(
        [
            Rule(
                ENABLED,
                rule_filter=Filter(prefix=prefix),
                rule_id="workbench-staging-exports-72h",
                expiration=Expiration(days=ttl_hours // 24),
            )
        ]
    )


def main() -> None:
    endpoint = os.environ["MINIO_ENDPOINT"]
    client = Minio(
        endpoint.removeprefix("http://").removeprefix("https://"),
        access_key=os.environ["MINIO_ACCESS_KEY"],
        secret_key=os.environ["MINIO_SECRET_KEY"],
        secure=endpoint.startswith("https://"),
    )
    lifecycle = _staging_lifecycle_config()
    buckets = {
        os.environ["SPEECHNEXUS_TRANSCRIPTION_INPUT_BUCKET"],
        os.environ["SPEECHNEXUS_OBJECT_STORAGE_BUCKET"],
        # Optional for older env files: fall back to the Artifact bucket so the
        # script keeps working when both share one bucket.
        os.environ.get("SPEECHNEXUS_EXECUTION_RESULT_BUCKET")
        or os.environ["SPEECHNEXUS_OBJECT_STORAGE_BUCKET"],
    }
    for bucket in sorted(buckets):
        if not client.bucket_exists(bucket):
            client.make_bucket(bucket)
        client.set_bucket_versioning(bucket, VersioningConfig(ENABLED))
        status = client.get_bucket_versioning(bucket)
        if status.status != ENABLED:
            raise RuntimeError(f"bucket versioning was not enabled: {bucket}")
        client.set_bucket_lifecycle(bucket, lifecycle)
        print(f"bucket ready: {bucket} (versioning enabled)")


if __name__ == "__main__":
    main()
