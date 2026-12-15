from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BeforeValidator, Field
from tools.cloud_adapter.enums import CloudTypes

from ffc_api.ffc_api_server.app.schemas.core import BaseSchema, IdSchema, ModelSource
from ffc_api.ffc_api_server.app.schemas.tags import TagRef
from ffc_api.ffc_api_server.app.utils import (
    timestamp_to_datetime,
    timestamp_to_datetime_or_none,
)


def _normalize_cloud_account_value(value):
    """OptScale stores enum names (`AWS_CNR`); this API exposes their values (`aws_cnr`)."""
    return value.lower() if isinstance(value, str) else value


DataSourceType = Annotated[CloudTypes, BeforeValidator(_normalize_cloud_account_value)]

ALLOWED_TYPES = [
    CloudTypes.AWS_CNR,
    CloudTypes.GCP_CNR,
    CloudTypes.AZURE_CNR,
    CloudTypes.AZURE_TENANT,
    CloudTypes.FOCUS,
]


class DataSourceBase(IdSchema, BaseSchema):
    name: Annotated[str, Field(examples=["Adobe subscription"])]
    type: DataSourceType
    account_id: Annotated[str | None, Field(examples=["203589795269"])] = None


class DataSourceRead(DataSourceBase):
    parent: Annotated[
        DataSourceBase | None,
        ModelSource("resolved_parent"),
        Field(
            description=(
                "The datasource this one sits under: the tenant for Azure and GCP "
                "children, the root account whose last billing import included it for "
                "linked AWS accounts. Unset when there is none, when a linked AWS "
                "account has not been imported by any root yet, or when that root was "
                "deleted."
            )
        ),
    ] = None
    tags: list[TagRef] = []
    last_import_at: int
    last_import_attempt_at: int
    last_import_attempt_error: str | None


class DataSourceWithConfig(DataSourceRead):
    config: dict[str, Any]
    auto_import: Annotated[bool, Field(examples=[True])]
    process_recommendations: Annotated[bool, Field(examples=[True])]


class DataSourceWithExpenses(DataSourceRead):
    forecast: Annotated[float | None, Field(examples=[325777.232])] = None
    resources: Annotated[int | None, Field(examples=[17])] = None
    cost: Annotated[float | None, Field(examples=[89011.43])] = None


class ImportStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    UNKNOWN = "unknown"


class AwsAccountType(StrEnum):
    MEMBER = "member"
    MANAGEMENT_STANDALONE = "management_standalone"


class AwsAuthenticationType(StrEnum):
    ASSUMED_ROLE = "assumed_role"
    ACCESS_KEY = "access_key"


class AwsExportType(StrEnum):
    LEGACY_CUR_EXPORT = "legacy_cur_export"
    STANDARD_DATA_EXPORT = "standard_data_export"


class AzureSubscriptionDetails(BaseSchema):
    connected_at: datetime | None
    parent: DataSourceBase | None = None
    subscription_id: Annotated[str | None, Field(examples=["5f3a1c2e-..."])] = None
    tenant_id: Annotated[str | None, Field(examples=["8b1d7e4a-..."])] = None
    client_id: Annotated[str | None, Field(examples=["c2a9f0b3-..."])] = None


class AzureTenantDetails(BaseSchema):
    connected_at: datetime | None
    tenant_id: Annotated[str | None, Field(examples=["8b1d7e4a-..."])] = None
    client_id: Annotated[str | None, Field(examples=["c2a9f0b3-..."])] = None


class AwsDetails(BaseSchema):
    """
    `assumed_role_name` is returned only for assumed role authentication,
    `access_key_id` only for access key authentication, the export fields only
    for root (non-linked) accounts and `root_account_id` only for linked ones:
    fields that don't apply are left unset and, like any null field, omitted
    from the response.
    """

    connected_at: datetime | None
    account_id: Annotated[str | None, Field(examples=["203589795269"])] = None
    account_type: AwsAccountType
    authentication_type: AwsAuthenticationType
    assumed_role_name: Annotated[str | None, Field(examples=["FinOpsReadOnly"])] = None
    access_key_id: Annotated[str | None, Field(examples=["AKIAIOSFODNN7EXAMPLE"])] = None
    root_account_id: Annotated[
        str | None,
        Field(
            description=(
                "AWS account ID of the root account whose last billing import included "
                "this linked account. It is kept even when that root is no longer a "
                "datasource, so it is returned also when `parent` is unset."
            ),
            examples=["203589795269"],
        ),
    ] = None
    export_type: AwsExportType | None = None
    use_edp_discount: bool | None = None
    export_name: Annotated[str | None, Field(examples=["optscale-export"])] = None
    bucket_name: Annotated[str | None, Field(examples=["optscale-bucket"])] = None
    bucket_prefix: Annotated[str | None, Field(examples=["reports"])] = None
    region_name: Annotated[str | None, Field(examples=["eu-central-1"])] = None
    included_regions: Annotated[list[str] | None, Field(examples=[["eu-central-1"]])] = None
    excluded_regions: Annotated[list[str] | None, Field(examples=[["us-east-1"]])] = None


class GcpDetails(BaseSchema):
    connected_at: datetime | None
    project_id: Annotated[str | None, Field(examples=["my-gcp-project"])] = None
    billing_dataset_name: Annotated[str | None, Field(examples=["billing_export"])] = None
    billing_table_name: Annotated[
        str | None, Field(examples=["gcp_billing_export_v1_0123AB_456CDE_789EFG"])
    ] = None
    billing_project_id: Annotated[str | None, Field(examples=["my-billing-project"])] = None


class FocusDetails(BaseSchema):
    """
    FOCUS cost and usage files in an S3-compatible storage: the bucket fields
    are unset for a manual upload datasource and `access_key_id` is unset when
    the bucket is accessed anonymously. The secret access key is never exposed.
    """

    connected_at: datetime | None
    bucket_name: Annotated[str | None, Field(examples=["focus-exports"])] = None
    bucket_prefix: Annotated[str | None, Field(examples=["reports"])] = None
    s3_endpoint: Annotated[str | None, Field(examples=["https://storage.example.com"])] = None
    region_name: Annotated[str | None, Field(examples=["eu-central-1"])] = None
    access_key_id: Annotated[str | None, Field(examples=["AKIAIOSFODNN7EXAMPLE"])] = None
    file_pattern: Annotated[str | None, Field(examples=[r"\.(csv|parquet)$"])] = None
    mapping: dict[str, Any] | None = None


DataSourceDetails = (
    AzureSubscriptionDetails | AzureTenantDetails | AwsDetails | GcpDetails | FocusDetails
)


class BillingInfo(BaseSchema):
    last_report_processed_at: datetime | None = None
    last_attempt_at: datetime | None = None
    status: ImportStatus
    error: Annotated[str | None, Field(examples=["Bucket not found"])] = None


class MetricsInfo(BaseSchema):
    last_retrieval_at: datetime | None = None
    last_attempt_at: datetime | None = None
    status: ImportStatus
    error: str | None = None


class DiscoveryItem(BaseSchema):
    resource_type: Annotated[str | None, Field(examples=["instance"])] = None
    enabled: bool | None = None
    last_discovery_at: datetime | None = None
    last_error_at: datetime | None = None
    status: ImportStatus
    error: str | None = None


class DataSourceDetailRead(DataSourceWithExpenses):
    details: DataSourceDetails | None = None
    billing: BillingInfo
    metrics: MetricsInfo
    discovery: list[DiscoveryItem] = []


class ReportImportState(StrEnum):
    SCHEDULED = "scheduled"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


class ReportImportRead(IdSchema, BaseSchema):
    """A single billing report import run of a datasource."""

    created_at: Annotated[datetime, BeforeValidator(timestamp_to_datetime)]
    # `reportimport.updated_at` is 0 while the run has never been updated
    updated_at: Annotated[datetime | None, BeforeValidator(timestamp_to_datetime_or_none)] = None
    state: Annotated[ReportImportState, BeforeValidator(_normalize_cloud_account_value)]
    state_reason: Annotated[str | None, Field(examples=["Bucket not found"])] = None


class DataSourceAdd(BaseSchema):
    name: Annotated[str, Field(examples=["AWS HQ"])]
    type: DataSourceType
    config: dict[str, Any]
    auto_import: Annotated[bool, Field(default=True, examples=[True])]
    process_recommendations: Annotated[bool, Field(default=True, examples=[True])]
