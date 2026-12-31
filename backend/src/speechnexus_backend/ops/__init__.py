"""Operational CLIs for credential-isolated role reconciliation and verification (WS-3 / S1.3)."""

from __future__ import annotations

from speechnexus_backend.ops.role_reconcile_cli import (
    MissingManagedRolesError,
    ReconcileReport,
    RoleDriftError,
    RoleOwnershipViolationError,
    UnsafeRoleGraphError,
    check_roles_own_no_objects,
    reconcile_roles,
)
from speechnexus_backend.ops.role_verify_cli import (
    RoleVerificationError,
    VerifyReport,
    verify_roles,
)

__all__ = [
    "MissingManagedRolesError",
    "ReconcileReport",
    "RoleDriftError",
    "RoleOwnershipViolationError",
    "RoleVerificationError",
    "UnsafeRoleGraphError",
    "VerifyReport",
    "check_roles_own_no_objects",
    "reconcile_roles",
    "verify_roles",
]
