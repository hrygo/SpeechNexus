"""Generated from contracts/bindings.json; do not edit."""

from typing import Any, Literal, overload

from . import admin_models as models
from .validation import validate_profile


@overload
def parse(name: Literal["WorkspaceCreateRequest"], value: Any) -> models.WorkspaceCreateRequest: ...


@overload
def parse(name: Literal["WorkspacePatch"], value: Any) -> models.WorkspacePatch: ...


@overload
def parse(name: Literal["Workspace"], value: Any) -> models.Workspace: ...


@overload
def parse(name: Literal["WorkspaceList"], value: Any) -> models.WorkspaceList: ...


@overload
def parse(name: Literal["ErrorResponse"], value: Any) -> models.ErrorResponse: ...


@overload
def parse(
    name: Literal["ProfileRevisionCreateRequest"], value: Any
) -> models.ProfileRevisionCreateRequest: ...


@overload
def parse(
    name: Literal["ModelBindingCreateRequest"], value: Any
) -> models.ModelBindingCreateRequest: ...


@overload
def parse(
    name: Literal["ProfilePublicationRequest"], value: Any
) -> models.ProfilePublicationRequest: ...


@overload
def parse(
    name: Literal["ProfileActivationRequest"], value: Any
) -> models.ProfileActivationRequest: ...


@overload
def parse(
    name: Literal["ProfilePublishedRevision"], value: Any
) -> models.ProfilePublishedRevision: ...


@overload
def parse(
    name: Literal["ModelBindingActivationRequest"], value: Any
) -> models.ModelBindingActivationRequest: ...


@overload
def parse(name: Literal["ModelBindingSummary"], value: Any) -> models.ModelBindingSummary: ...


@overload
def parse(name: Literal["ModelBindingList"], value: Any) -> models.ModelBindingList: ...


@overload
def parse(name: Literal["ResourcePool"], value: Any) -> models.ResourcePool: ...


@overload
def parse(name: Literal["ResourcePoolList"], value: Any) -> models.ResourcePoolList: ...


@overload
def parse(name: Literal["CapacityManifestRecord"], value: Any) -> models.CapacityManifestRecord: ...


@overload
def parse(
    name: Literal["QualificationReportRecord"], value: Any
) -> models.QualificationReportRecord: ...


@overload
def parse(name: Literal["AuditEvent"], value: Any) -> models.AuditEvent: ...


@overload
def parse(name: Literal["AuditEventList"], value: Any) -> models.AuditEventList: ...


@overload
def parse(name: Literal["AuditChangeSummary"], value: Any) -> models.AuditChangeSummary: ...


@overload
def parse(name: Literal["ModelInstanceList"], value: Any) -> models.ModelInstanceList: ...


@overload
def parse(name: Literal["ModelRuntimeInstance"], value: Any) -> models.ModelRuntimeInstance: ...


@overload
def parse(name: Literal["TopologyZoneSummary"], value: Any) -> models.TopologyZoneSummary: ...


@overload
def parse(name: Literal["TopologyComputeNode"], value: Any) -> models.TopologyComputeNode: ...


@overload
def parse(name: Literal["StorageWitnessSummary"], value: Any) -> models.StorageWitnessSummary: ...


@overload
def parse(
    name: Literal["ClusterTopologySnapshot"], value: Any
) -> models.ClusterTopologySnapshot: ...


@overload
def parse(name: Literal["GoldenSignalsSummary"], value: Any) -> models.GoldenSignalsSummary: ...


@overload
def parse(
    name: Literal["PipelineLatencyQuantiles"], value: Any
) -> models.PipelineLatencyQuantiles: ...


@overload
def parse(name: Literal["SloDailyWindow"], value: Any) -> models.SloDailyWindow: ...


@overload
def parse(name: Literal["SloBudgetSummary"], value: Any) -> models.SloBudgetSummary: ...


@overload
def parse(name: Literal["ObservabilitySummary"], value: Any) -> models.ObservabilitySummary: ...


@overload
def parse(
    name: Literal["ObservabilityTimeseriesPoint"], value: Any
) -> models.ObservabilityTimeseriesPoint: ...


@overload
def parse(
    name: Literal["ObservabilityTimeseries"], value: Any
) -> models.ObservabilityTimeseries: ...


@overload
def parse(name: Literal["ModelTierCombo"], value: Any) -> models.ModelTierCombo: ...


@overload
def parse(name: Literal["ModelTierComboList"], value: Any) -> models.ModelTierComboList: ...


@overload
def parse(name: Literal["WorkspaceQuotaSnapshot"], value: Any) -> models.WorkspaceQuotaSnapshot: ...


@overload
def parse(
    name: Literal["WorkspaceDailyUsageBucket"], value: Any
) -> models.WorkspaceDailyUsageBucket: ...


@overload
def parse(name: Literal["WorkspaceUsageSummary"], value: Any) -> models.WorkspaceUsageSummary: ...


@overload
def parse(name: Literal["AdminJobsFunnel"], value: Any) -> models.AdminJobsFunnel: ...


def parse(name: str, value: Any) -> Any:
    return validate_profile("admin", name, value)
