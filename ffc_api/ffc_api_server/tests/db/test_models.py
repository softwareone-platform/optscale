from datetime import UTC, datetime, timedelta

import pytest
from ffc_api.ffc_api_server.app.db.handlers import DataSourceHandler, UserHandler
from ffc_api.ffc_api_server.app.db.models.ffc import Tag
from ffc_api.ffc_api_server.app.db.models.optscale import (
    AuthUser,
    DataSource,
    Organization,
    ReportImport,
    User,
)
from ffc_api.ffc_api_server.app.enums import RoleName, RoleType, TagResourceType
from ffc_api.ffc_api_server.tests.types import ModelFactory
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer


async def test_tag_defaults(db_session: AsyncSession):
    tag = Tag(name="env", value="prod", resource_id="ORG-1")
    db_session.add(tag)
    await db_session.commit()
    await db_session.refresh(tag)

    assert tag.resource_type == TagResourceType.ORGANIZATION
    assert tag.deleted_ts == 0
    assert tag.deleted_at is None


async def test_user_is_admin_hybrid_property(db_session: AsyncSession, organization_admin: User):
    user = await UserHandler(db_session).get(organization_admin.id)

    assert user.is_admin is True


async def test_user_is_admin_expression(
    db_session: AsyncSession,
    organization: Organization,
    organization_admin: User,
    auth_user_factory: ModelFactory[AuthUser],
    assignment_factory,
    user_factory: ModelFactory[User],
):
    member_auth_user = await auth_user_factory(email="member@test.org.com")
    await assignment_factory(
        auth_user=member_auth_user,
        resource_id=organization.id,
        role=RoleName.MEMBER,
        resource_type=RoleType.ORGANIZATION,
    )
    member = await user_factory(organization=organization, auth_user=member_auth_user)

    result = await db_session.execute(select(User.id).where(User.is_admin.is_(True)))

    admin_ids = set(result.scalars().all())
    assert organization_admin.id in admin_ids
    assert member.id not in admin_ids


async def test_auth_user_last_login(
    db_session: AsyncSession,
    organization_admin: User,
    auth_user_factory: ModelFactory[AuthUser],
    token_factory,
):
    auth_user = await auth_user_factory(email="login@test.org.com")
    older = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=2)
    newer = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
    await token_factory(auth_user=auth_user, created_at=older)
    await token_factory(auth_user=auth_user, created_at=newer)
    db_session.expunge_all()

    result = await db_session.execute(
        select(AuthUser).where(AuthUser.id == auth_user.id).options(undefer(AuthUser.last_login))
    )
    fetched = result.scalar_one()

    assert fetched.last_login == newer


async def test_datasource_last_import_source_relationship(
    db_session: AsyncSession,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    root = await datasource_factory(
        organization=organization, name="AWS root", type="aws_cnr", account_id="203589795269"
    )
    linked = await datasource_factory(
        organization=organization, type="aws_cnr", last_import_source=root
    )

    fetched = await DataSourceHandler(db_session).get(linked.id)

    assert fetched.last_import_source_id == root.id
    assert fetched.last_import_source_account_id == "203589795269"
    assert fetched.last_import_source is not None
    assert fetched.last_import_source.id == root.id


async def test_datasource_resolved_parent_of_aws_linked_is_the_last_import_source(
    db_session: AsyncSession,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    root = await datasource_factory(organization=organization, type="aws_cnr")
    linked = await datasource_factory(
        organization=organization, type="aws_cnr", last_import_source=root
    )

    fetched = await DataSourceHandler(db_session).get(linked.id)

    assert fetched.resolved_parent is not None
    assert fetched.resolved_parent.id == root.id


@pytest.mark.parametrize(
    ("type", "deleted_at", "same_organization", "has_import_source"),
    [
        pytest.param("aws_cnr", 0, True, False, id="never-imported"),
        pytest.param("aws_cnr", 1700000000, True, True, id="deleted-root"),
        pytest.param("aws_cnr", 0, False, True, id="root-of-another-organization"),
        pytest.param("azure_cnr", 0, True, True, id="not-an-aws-datasource"),
    ],
)
async def test_datasource_resolved_parent_is_none(
    db_session: AsyncSession,
    organization: Organization,
    organization_factory: ModelFactory[Organization],
    datasource_factory: ModelFactory[DataSource],
    type: str,
    deleted_at: int,
    same_organization: bool,
    has_import_source: bool,
):
    root_organization = (
        organization if same_organization else await organization_factory(name="Other org")
    )
    root = await datasource_factory(
        organization=root_organization, type="aws_cnr", deleted_at=deleted_at
    )
    datasource = await datasource_factory(
        organization=organization,
        type=type,
        last_import_source=root if has_import_source else None,
    )

    fetched = await DataSourceHandler(db_session).get(datasource.id)

    assert fetched.resolved_parent is None


async def test_datasource_resolved_parent_of_a_tenant_child_is_the_tenant(
    db_session: AsyncSession,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
):
    tenant = await datasource_factory(organization=organization, name="Tenant", type="azure_tenant")
    subscription = await datasource_factory(
        organization=organization, type="azure_cnr", parent=tenant
    )

    fetched = await DataSourceHandler(db_session).get(subscription.id)

    assert fetched.resolved_parent is not None
    assert fetched.resolved_parent.id == tenant.id


async def test_report_import_datetime_hybrids_in_python(
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    report_import_factory: ModelFactory[ReportImport],
):
    datasource = await datasource_factory(organization=organization)
    updated = await report_import_factory(
        datasource=datasource, created_at=1796817741, updated_at=1796817850
    )
    never_updated = await report_import_factory(datasource=datasource, created_at=1796824953)

    assert updated.created_at_dt == datetime(2026, 12, 9, 12, 2, 21, tzinfo=UTC)
    assert updated.updated_at_dt == datetime(2026, 12, 9, 12, 4, 10, tzinfo=UTC)
    assert never_updated.created_at_dt == datetime(2026, 12, 9, 14, 2, 33, tzinfo=UTC)
    assert never_updated.updated_at_dt is None


async def test_report_import_datetime_hybrids_in_sql(
    db_session: AsyncSession,
    organization: Organization,
    datasource_factory: ModelFactory[DataSource],
    report_import_factory: ModelFactory[ReportImport],
):
    datasource = await datasource_factory(organization=organization)
    updated = await report_import_factory(
        datasource=datasource, created_at=1796817741, updated_at=1796817850
    )
    never_updated = await report_import_factory(datasource=datasource, created_at=1796824953)

    result = await db_session.execute(
        select(ReportImport.id).where(
            ReportImport.created_at_dt < datetime(2026, 12, 9, 13, tzinfo=UTC)
        )
    )
    assert set(result.scalars().all()) == {updated.id}

    result = await db_session.execute(
        select(ReportImport.id).where(ReportImport.updated_at_dt.is_(None))
    )
    assert set(result.scalars().all()) == {never_updated.id}
