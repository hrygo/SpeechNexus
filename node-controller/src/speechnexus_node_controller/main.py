"""Console entry point and one-shot live Pod adoption CLI for the restricted node controller."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from speechnexus_node_controller.infrastructure.kubernetes_api import (
    KubernetesApi,
    KubernetesApiSettings,
)
from speechnexus_node_controller.infrastructure.pod_adoption import adopt_live_pods
from speechnexus_node_controller.infrastructure.template_config import load_approved_templates
from speechnexus_node_controller.settings import KUBERNETES_RUNTIME, Settings


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="speechnexus-node-controller",
        description="Restricted node-scoped controller for approved runtime instance lifecycles",
    )
    parser.add_argument(
        "--adopt-live-pods",
        action="store_true",
        help="Verify and adopt running Kubernetes engine Pods into stateless ConfigMap receipts",
    )
    parser.add_argument(
        "--ledger-snapshot",
        type=Path,
        default=None,
        help="Path to schema-v1 ledger snapshot JSON required with --adopt-live-pods",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def run_adopt_cli(
    snapshot_path: Path,
    *,
    settings: Settings | None = None,
    api: KubernetesApi | None = None,
) -> int:
    """Execute ``--adopt-live-pods --ledger-snapshot`` returning 0 on adoption or 2 on mismatch."""
    resolved = settings or Settings()
    if resolved.runtime != KUBERNETES_RUNTIME:
        sys.stderr.write(
            json.dumps(
                {
                    "status": "invalid_runtime",
                    "error": "--adopt-live-pods requires SPEECHNEXUS_CONTROLLER_RUNTIME=k8s",
                }
            )
            + "\n"
        )
        return 2
    approved = load_approved_templates(resolved.approved_templates_file)
    owned_api: KubernetesApi | None = None
    if api is None:
        assert resolved.k8s_namespace is not None
        assert resolved.k8s_service_account_name is not None
        owned_api = KubernetesApi(
            settings=KubernetesApiSettings(
                namespace=resolved.k8s_namespace,
                service_account_name=resolved.k8s_service_account_name,
                request_timeout_seconds=resolved.k8s_request_timeout_seconds,
            )
        )
        active_api = owned_api
    else:
        active_api = api
    try:
        return adopt_live_pods(
            api=active_api,
            node_id=resolved.node_id,
            snapshot_path=snapshot_path,
            approved_templates=approved,
        )
    finally:
        if owned_api is not None:
            owned_api.close()


def main(argv: Sequence[str] | None = None) -> None:
    args = _parse_args(argv)
    if args.adopt_live_pods or args.ledger_snapshot is not None:
        if not args.adopt_live_pods or args.ledger_snapshot is None:
            sys.stderr.write(
                "--adopt-live-pods and --ledger-snapshot <json_path> must be provided together\n"
            )
            raise SystemExit(2)
        raise SystemExit(run_adopt_cli(args.ledger_snapshot))

    settings = Settings()
    uvicorn.run(
        "speechnexus_node_controller.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
        proxy_headers=False,
        server_header=False,
        workers=1,
    )
