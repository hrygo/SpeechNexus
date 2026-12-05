"""Names shared by the workload and approved-template ConfigMap renderers."""

import re
from collections.abc import Mapping

EXISTING_CONTROLLER_NODE = "node-megacube-1"
_EXISTING_GATEWAY = "gateway-megacube-1"
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def resource_suffix(node_id: str) -> str:
    # The app label and HTTPS Service name must each fit in 63 characters.
    if not 3 <= len(node_id) <= 35 or _DNS_LABEL.fullmatch(node_id) is None:
        raise ValueError("--node-id must be a lowercase DNS label of 3 to 35 characters")
    return "" if node_id == EXISTING_CONTROLLER_NODE else f"-{node_id}"


def kubernetes_node_name(name: str) -> str:
    if len(name) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in name.split(".")):
        raise ValueError("--node-name must be the Kubernetes Node's metadata.name")
    return name


def compute_identities(values: Mapping[str, str]) -> tuple[str, str]:
    node = values.get("COMPUTE_NODE_ID")
    gateway = values.get("COMPUTE_GATEWAY_ID")
    if node is None and gateway is None:
        return EXISTING_CONTROLLER_NODE, _EXISTING_GATEWAY
    if node is None or gateway is None:
        raise ValueError("Set COMPUTE_NODE_ID and COMPUTE_GATEWAY_ID together")
    resource_suffix(node)
    if len(gateway) < 3 or _DNS_LABEL.fullmatch(gateway) is None:
        raise ValueError("COMPUTE_GATEWAY_ID must be a lowercase DNS label of 3 to 63 characters")
    return node, gateway
