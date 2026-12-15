from datetime import UTC, datetime

import pytest
from ffc_api.ffc_api_server.app.db.models.ffc import Tag
from ffc_api.ffc_api_server.app.db.models.optscale import DataSource, Organization, ReportImport
from ffc_api.ffc_api_server.app.enums import TagResourceType
from ffc_api.ffc_api_server.tests.types import ModelFactory
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine


async def test_get_datasources(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    await datasource_factory(organization=organization, name="ds-1", type="aws_cnr")
    await datasource_factory(organization=organization, name="ds-2", type="azure_cnr")

    response = await admin_client.get("/admin/datasources")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert {item["name"] for item in data["items"]} == {"ds-1", "ds-2"}


async def test_get_datasources_with_parent(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    parent = await datasource_factory(organization=organization, name="Tenant", type="azure_tenant")
    await datasource_factory(
        organization=organization,
        name="Subscription",
        type="azure_cnr",
        parent=parent,
        account_id="1111",
        last_import_at=1677722000,
        last_import_attempt_at=1677722002,
        last_import_attempt_error="credentials expired",
    )

    response = await admin_client.get(
        "/admin/datasources?and(eq(name,Subscription),eq(datasource_id,1111))"
    )

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["parent"]["id"] == parent.id
    assert item["parent"]["name"] == "Tenant"
    assert item["parent"]["type"] == "azure_tenant"
    assert item["last_import_at"] == 1677722000
    assert item["last_import_attempt_at"] == 1677722002
    assert item["last_import_attempt_error"] == "credentials expired"


async def test_get_datasource_by_id(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    mock_rest_api_client,
):
    datasource = await datasource_factory(organization=organization)
    mock_rest_api_client.return_value.cloud_account_get.return_value = (
        200,
        {"id": datasource.id, "config": {}},
    )

    response = await admin_client.get(f"/admin/datasources/{datasource.id}")

    assert response.status_code == 200
    assert response.json()["id"] == datasource.id
    mock_rest_api_client.return_value.cloud_account_get.assert_called_once_with(
        datasource.id, details=True
    )


async def test_get_datasource_by_id_not_found(admin_client: AsyncClient):
    response = await admin_client.get("/admin/datasources/fake-ds")

    assert response.status_code == 404
    assert response.json() == {"detail": "DataSource with ID `fake-ds` wasn't found."}


async def test_get_tags_by_datasource_id(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    tag_factory: ModelFactory[Tag],
):
    datasource = await datasource_factory(organization=organization)
    await tag_factory(
        resource_id=datasource.id,
        name="owner",
        value="platform",
        resource_type=TagResourceType.DATA_SOURCE,
    )
    await tag_factory(
        resource_id=datasource.id,
        name="org-scoped",
        value="x",
        resource_type=TagResourceType.ORGANIZATION,
    )

    response = await admin_client.get(f"/admin/datasources/{datasource.id}/tags")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["name"] == "owner"


async def test_get_tag_by_datasource_id_by_name(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    tag_factory: ModelFactory[Tag],
):
    datasource = await datasource_factory(organization=organization)
    tag = await tag_factory(
        resource_id=datasource.id,
        name="owner",
        value="platform",
        resource_type=TagResourceType.DATA_SOURCE,
    )

    response = await admin_client.get(f"/admin/datasources/{datasource.id}/tags/owner")

    assert response.status_code == 200
    assert response.json()["id"] == str(tag.id)


async def test_get_tag_by_datasource_id_not_found(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    datasource = await datasource_factory(organization=organization)

    response = await admin_client.get(f"/admin/datasources/{datasource.id}/tags/fake-tag")

    assert response.status_code == 404


async def test_get_deleted_tag_by_datasource_id(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    tag_factory: ModelFactory[Tag],
):
    datasource = await datasource_factory(organization=organization)
    await tag_factory(
        resource_id=datasource.id,
        name="owner",
        value="platform",
        resource_type=TagResourceType.DATA_SOURCE,
        deleted_at=datetime.now(UTC),
        deleted_ts=1700000000,
    )

    response = await admin_client.get(f"/admin/datasources/{datasource.id}/tags/owner")

    assert response.status_code == 404


ROOT_ACCOUNT_ID = "203589795269"
LINKED_ACCOUNT_ID = "116522376142"


async def test_get_datasources_aws_linked_returns_root_as_parent(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    root = await datasource_factory(
        organization=organization, name="AWS root", type="aws_cnr", account_id=ROOT_ACCOUNT_ID
    )
    linked = await datasource_factory(
        organization=organization,
        name="rdcmprod",
        type="aws_cnr",
        account_id=LINKED_ACCOUNT_ID,
        last_import_source=root,
    )

    response = await admin_client.get("/admin/datasources")

    assert response.status_code == 200
    item = next(i for i in response.json()["items"] if i["id"] == linked.id)
    assert item["parent"] == {
        "id": root.id,
        "name": "AWS root",
        "type": "aws_cnr",
        "account_id": ROOT_ACCOUNT_ID,
    }


async def test_get_datasources_aws_linked_never_imported_has_no_parent(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    linked = await datasource_factory(
        organization=organization, name="rdcmprod", type="aws_cnr", account_id=LINKED_ACCOUNT_ID
    )

    response = await admin_client.get("/admin/datasources")

    assert response.status_code == 200
    item = next(i for i in response.json()["items"] if i["id"] == linked.id)
    assert "parent" not in item


async def test_get_datasources_aws_linked_with_deleted_root_has_no_parent(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    root = await datasource_factory(
        organization=organization,
        name="AWS root",
        type="aws_cnr",
        account_id=ROOT_ACCOUNT_ID,
        deleted_at=1700000000,
    )
    linked = await datasource_factory(
        organization=organization,
        name="rdcmprod",
        type="aws_cnr",
        account_id=LINKED_ACCOUNT_ID,
        last_import_source=root,
    )

    response = await admin_client.get("/admin/datasources")

    assert response.status_code == 200
    item = next(i for i in response.json()["items"] if i["id"] == linked.id)
    assert "parent" not in item


async def test_get_datasources_aws_linked_with_root_of_other_organization_has_no_parent(
    admin_client: AsyncClient,
    organization: Organization,
    organization_factory: ModelFactory[Organization],
    datasource_factory: ModelFactory[DataSource],
):
    other_organization = await organization_factory(name="Other org")
    root = await datasource_factory(
        organization=other_organization,
        name="AWS root",
        type="aws_cnr",
        account_id=ROOT_ACCOUNT_ID,
    )
    linked = await datasource_factory(
        organization=organization,
        name="rdcmprod",
        type="aws_cnr",
        account_id=LINKED_ACCOUNT_ID,
        last_import_source=root,
    )

    response = await admin_client.get("/admin/datasources")

    assert response.status_code == 200
    item = next(i for i in response.json()["items"] if i["id"] == linked.id)
    assert "parent" not in item


async def test_get_datasources_aws_root_has_no_parent(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    root = await datasource_factory(
        organization=organization, name="AWS root", type="aws_cnr", account_id=ROOT_ACCOUNT_ID
    )

    response = await admin_client.get("/admin/datasources")

    assert response.status_code == 200
    item = next(i for i in response.json()["items"] if i["id"] == root.id)
    assert "parent" not in item


async def test_get_datasources_last_import_source_is_ignored_for_non_aws(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    """Only `aws_cnr` resolves its parent from the last import source."""
    root = await datasource_factory(
        organization=organization, name="AWS root", type="aws_cnr", account_id=ROOT_ACCOUNT_ID
    )
    subscription = await datasource_factory(
        organization=organization, name="Subscription", type="azure_cnr", last_import_source=root
    )

    response = await admin_client.get("/admin/datasources")

    assert response.status_code == 200
    item = next(i for i in response.json()["items"] if i["id"] == subscription.id)
    assert "parent" not in item


async def test_get_datasources_resolves_roots_with_a_constant_number_of_queries(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    db_engine: AsyncEngine,
):
    async def count_selects() -> int:
        statements: list[str] = []

        def record(_conn, _cursor, statement, *_args):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(db_engine.sync_engine, "before_cursor_execute", record)
        try:
            response = await admin_client.get("/admin/datasources")
        finally:
            event.remove(db_engine.sync_engine, "before_cursor_execute", record)
        assert response.status_code == 200
        return len(statements)

    root = await datasource_factory(
        organization=organization, name="AWS root", type="aws_cnr", account_id=ROOT_ACCOUNT_ID
    )
    for index in range(2):
        await datasource_factory(
            organization=organization, name=f"linked-{index}", last_import_source=root
        )
    with_two_linked = await count_selects()

    for index in range(2, 8):
        await datasource_factory(
            organization=organization, name=f"linked-{index}", last_import_source=root
        )
    with_eight_linked = await count_selects()

    assert with_eight_linked == with_two_linked


async def test_openapi_documents_how_the_parent_is_resolved(api_client: AsyncClient):
    schemas = (await api_client.get("/openapi.json")).json()["components"]["schemas"]

    parent = schemas["DataSourceRead"]["properties"]["parent"]["description"]
    assert "tenant for Azure and GCP children" in parent
    assert "root account whose last billing import included it" in parent

    root_account_id = schemas["AwsDetails"]["properties"]["root_account_id"]
    assert root_account_id["examples"] == ["203589795269"]
    assert "kept even when that root is no longer a datasource" in root_account_id["description"]


async def test_get_imports_by_datasource_id(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    report_import_factory: ModelFactory[ReportImport],
):
    datasource = await datasource_factory(organization=organization)
    other_datasource = await datasource_factory(organization=organization)
    completed = await report_import_factory(
        datasource=datasource, state="COMPLETED", created_at=1796817741, updated_at=1796817850
    )
    scheduled = await report_import_factory(
        datasource=datasource, state="SCHEDULED", created_at=1796824953
    )
    await report_import_factory(datasource=other_datasource, created_at=1796828000)

    response = await admin_client.get(
        f"/admin/datasources/{datasource.id}/imports?order_by(-created_at)"
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert data["items"] == [
        {
            "id": scheduled.id,
            "created_at": "2026-12-09T14:02:33Z",
            "state": "scheduled",
        },
        {
            "id": completed.id,
            "created_at": "2026-12-09T12:02:21Z",
            "updated_at": "2026-12-09T12:04:10Z",
            "state": "completed",
        },
    ]


async def test_get_imports_by_datasource_id_excludes_deleted(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    report_import_factory: ModelFactory[ReportImport],
):
    datasource = await datasource_factory(organization=organization)
    kept = await report_import_factory(datasource=datasource)
    await report_import_factory(datasource=datasource, deleted_at=1796817850)

    response = await admin_client.get(f"/admin/datasources/{datasource.id}/imports")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["id"] == kept.id


async def test_get_imports_by_datasource_id_with_failure_reason(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    report_import_factory: ModelFactory[ReportImport],
):
    datasource = await datasource_factory(organization=organization)
    await report_import_factory(
        datasource=datasource, state="FAILED", state_reason="Bucket not found"
    )

    response = await admin_client.get(f"/admin/datasources/{datasource.id}/imports")

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["state"] == "failed"
    assert item["state_reason"] == "Bucket not found"


async def test_get_imports_by_datasource_id_pagination(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    report_import_factory: ModelFactory[ReportImport],
):
    datasource = await datasource_factory(organization=organization)
    for offset in range(5):
        await report_import_factory(datasource=datasource, created_at=1796736000 + offset * 3600)

    response = await admin_client.get(
        f"/admin/datasources/{datasource.id}/imports?order_by(-created_at)&limit=2"
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 5
    assert data["limit"] == 2
    assert data["offset"] == 0
    assert [item["created_at"] for item in data["items"]] == [
        "2026-12-08T17:20:00Z",
        "2026-12-08T16:20:00Z",
    ]

    response = await admin_client.get(
        f"/admin/datasources/{datasource.id}/imports?order_by(-created_at)&limit=2&offset=2"
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 5
    assert data["offset"] == 2
    assert [item["created_at"] for item in data["items"]] == [
        "2026-12-08T15:20:00Z",
        "2026-12-08T14:20:00Z",
    ]


@pytest.mark.parametrize(
    ("rql", "expected_states"),
    [
        ("eq(state,failed)", ["failed"]),
        ("ne(state,completed)", ["scheduled", "failed"]),
        ("in(state,(failed,scheduled))", ["scheduled", "failed"]),
    ],
)
async def test_get_imports_by_datasource_id_filtered_by_state(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    report_import_factory: ModelFactory[ReportImport],
    rql: str,
    expected_states: list[str],
):
    datasource = await datasource_factory(organization=organization)
    await report_import_factory(datasource=datasource, state="COMPLETED", created_at=1796736000)
    await report_import_factory(datasource=datasource, state="FAILED", created_at=1796739600)
    await report_import_factory(datasource=datasource, state="SCHEDULED", created_at=1796743200)

    response = await admin_client.get(
        f"/admin/datasources/{datasource.id}/imports?{rql}&order_by(-created_at)"
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == len(expected_states)
    assert [item["state"] for item in data["items"]] == expected_states


async def test_get_imports_by_datasource_id_filtered_by_created_at(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    report_import_factory: ModelFactory[ReportImport],
):
    datasource = await datasource_factory(organization=organization)
    await report_import_factory(datasource=datasource, created_at=1796817741)  # 12:02:21
    recent = await report_import_factory(datasource=datasource, created_at=1796824953)  # 14:02:33

    response = await admin_client.get(
        f"/admin/datasources/{datasource.id}/imports?gt(created_at,2026-12-09T13:00:00Z)"
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["id"] == recent.id


async def test_get_imports_by_datasource_id_filtered_by_updated_at(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    report_import_factory: ModelFactory[ReportImport],
):
    datasource = await datasource_factory(organization=organization)
    stuck = await report_import_factory(
        datasource=datasource,
        state="IN_PROGRESS",
        created_at=1796810400,
        updated_at=1796810500,  # 2026-12-09 10:01:40
    )
    # never updated: `updated_at` is 0 and must not be read as the Unix epoch
    await report_import_factory(datasource=datasource, state="IN_PROGRESS", created_at=1796824953)

    response = await admin_client.get(
        f"/admin/datasources/{datasource.id}/imports"
        "?and(eq(state,in_progress),lt(updated_at,2026-12-09T12:00:00Z))"
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["id"] == stuck.id


async def test_get_imports_by_datasource_id_explicit_ordering(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    report_import_factory: ModelFactory[ReportImport],
):
    datasource = await datasource_factory(organization=organization)
    oldest = await report_import_factory(datasource=datasource, created_at=1796817741)
    newest = await report_import_factory(datasource=datasource, created_at=1796824953)

    response = await admin_client.get(
        f"/admin/datasources/{datasource.id}/imports?order_by(created_at)"
    )

    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [oldest.id, newest.id]


async def test_get_imports_by_datasource_id_not_found(admin_client: AsyncClient):
    response = await admin_client.get("/admin/datasources/fake-ds/imports")

    assert response.status_code == 404
    assert response.json() == {"detail": "DataSource with ID `fake-ds` wasn't found."}


async def test_get_imports_by_datasource_id_invalid_rql(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    datasource = await datasource_factory(organization=organization)

    response = await admin_client.get(
        f"/admin/datasources/{datasource.id}/imports?eq(state,not-a-state)"
    )

    assert response.status_code == 400
    assert "not a valid state" in response.json()["detail"]


async def test_get_imports_by_datasource_id_unknown_field(
    admin_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    datasource = await datasource_factory(organization=organization)

    response = await admin_client.get(
        f"/admin/datasources/{datasource.id}/imports?eq(import_file,report.csv)"
    )

    assert response.status_code == 400


async def test_get_imports_by_datasource_id_without_cluster_secret(
    api_client: AsyncClient,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    datasource = await datasource_factory(organization=organization)

    response = await api_client.get(f"/admin/datasources/{datasource.id}/imports")

    assert response.status_code == 403
