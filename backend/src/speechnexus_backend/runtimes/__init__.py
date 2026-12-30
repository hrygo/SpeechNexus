"""Runtime composition helpers and single-query batch privilege verification."""

from speechnexus_backend.runtimes.batch_privilege_verifier import (
    ALLOWED_MUX_ROLES,
    HIGH_SENSITIVITY_DEDICATED_ROLES,
    ApiMultiplexedPools,
    BatchPrivilegeVerifier,
    PrivilegePreflightReport,
    enabled_api_mux_roles,
    load_role_grants_manifest,
)

__all__ = [
    "ALLOWED_MUX_ROLES",
    "HIGH_SENSITIVITY_DEDICATED_ROLES",
    "ApiMultiplexedPools",
    "BatchPrivilegeVerifier",
    "PrivilegePreflightReport",
    "enabled_api_mux_roles",
    "load_role_grants_manifest",
]
