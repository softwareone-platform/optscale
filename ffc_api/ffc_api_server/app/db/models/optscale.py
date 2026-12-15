"""
OptScale database models (read-only).

These models are NOT tracked by Alembic migrations.
"""

from datetime import UTC, datetime
from typing import Optional

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    and_,
    exists,
    func,
    select,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    column_property,
    declared_attr,
    foreign,
    mapped_column,
    relationship,
    remote,
)
from tools.cloud_adapter.enums import CloudTypes

from ffc_api.ffc_api_server.app.conf import get_settings
from ffc_api.ffc_api_server.app.db.models.ffc import Tag
from ffc_api.ffc_api_server.app.enums import RoleName, RoleType, TagResourceType

settings = get_settings()

DB_SCHEMA = settings.mysql_db
AUTH_DB_SCHEMA = settings.auth_db


class Base(DeclarativeBase):
    pass


class IDMixin:
    id: Mapped[str | int] = mapped_column(String(36), primary_key=True)


class Organization(Base, IDMixin):
    __tablename__ = "organization"
    __table_args__ = {"schema": DB_SCHEMA}

    name: Mapped[str] = mapped_column(String)
    is_demo: Mapped[bool] = mapped_column(Boolean)
    currency: Mapped[str] = mapped_column(String)
    disabled: Mapped[bool] = mapped_column(Boolean)
    deleted_at: Mapped[int] = mapped_column(Integer)
    pool_id: Mapped[str | None] = mapped_column(String, nullable=True)

    cloudaccounts: Mapped[list["DataSource"]] = relationship(
        "DataSource",
        back_populates="organization",
    )

    tags = relationship(
        Tag,
        primaryjoin=lambda: and_(
            foreign(Tag.resource_id) == Organization.id,
            Tag.resource_type == TagResourceType.ORGANIZATION,
            Tag.deleted_at.is_(None),
        ),
        viewonly=True,
        lazy="selectin",
    )


class Pool(Base, IDMixin):
    __tablename__ = "pool"
    __table_args__ = {"schema": DB_SCHEMA}

    limit: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String)
    organization_id: Mapped[str] = mapped_column(String)
    purpose: Mapped[str] = mapped_column(String)
    default_owner_id: Mapped[str | None] = mapped_column(String, nullable=True)
    deleted_at: Mapped[int] = mapped_column(Integer)


class Role(Base):
    __tablename__ = "role"
    __table_args__ = {"schema": AUTH_DB_SCHEMA}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), index=True)
    purpose: Mapped[str] = mapped_column(String(64))
    deleted_at: Mapped[int] = mapped_column(Integer)


class Type(Base):
    __tablename__ = "type"
    __table_args__ = {"schema": AUTH_DB_SCHEMA}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(24), index=True)


class User(Base, IDMixin):
    __tablename__ = "employee"
    __table_args__ = {"schema": DB_SCHEMA}

    name: Mapped[str | None] = mapped_column(String)
    organization_id: Mapped[str] = mapped_column(String)
    auth_user_id: Mapped[str | None] = mapped_column(String)
    auth_user: Mapped[Optional["AuthUser"]] = relationship(
        "AuthUser",
        primaryjoin="foreign(User.auth_user_id) == AuthUser.id",
        viewonly=True,
        lazy="raise",
    )
    created_at: Mapped[int] = mapped_column(Integer)
    deleted_at: Mapped[int] = mapped_column(Integer)

    tags = relationship(
        Tag,
        primaryjoin=lambda: and_(
            foreign(Tag.resource_id) == User.id,
            Tag.resource_type == TagResourceType.USER,
            Tag.deleted_at.is_(None),
        ),
        viewonly=True,
        lazy="selectin",
    )

    @hybrid_property
    def is_admin(self) -> bool:
        from ffc_api.ffc_api_server.app.services.roles_loader import get_roles

        if self.auth_user is None:
            return False
        roles = get_roles()
        return any(
            roles.get_role_name(a.role_id) == RoleName.MANAGER.value
            and roles.get_type_name(a.type_id) == RoleType.ORGANIZATION.value
            for a in self.auth_user.assignments
        )

    @is_admin.inplace.expression
    @classmethod
    def _is_admin_expr(cls):
        return (
            exists()
            .where(
                Assignment.user_id == cls.auth_user_id,
                Assignment.role_id == Role.id,
                Role.name == RoleName.MANAGER.value,
                Assignment.type_id == Type.id,
                Type.name == RoleType.ORGANIZATION.value,
            )
            .label("is_admin")
        )

    @hybrid_property
    def created_at_dt(self) -> datetime:
        return datetime.fromtimestamp(self.created_at, tz=UTC)

    @created_at_dt.inplace.expression
    @classmethod
    def _created_at_dt_expr(cls):
        return func.from_unixtime(cls.created_at, type_=DateTime)


class DataSource(Base):
    __tablename__ = "cloudaccount"
    __table_args__ = {"schema": DB_SCHEMA}

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    type: Mapped[str] = mapped_column(String)
    config: Mapped[str] = mapped_column(Text)
    auto_import: Mapped[bool] = mapped_column(Boolean)
    process_recommendations: Mapped[bool] = mapped_column(Boolean)
    deleted_at: Mapped[int] = mapped_column(Integer)
    organization_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey(f"{DB_SCHEMA}.organization.id"),
    )
    organization: Mapped["Organization"] = relationship(back_populates="cloudaccounts")
    account_id: Mapped[str | None] = mapped_column(String, nullable=True)
    last_import_at: Mapped[int] = mapped_column(Integer)
    last_import_attempt_at: Mapped[int] = mapped_column(Integer)
    last_import_attempt_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey(f"{DB_SCHEMA}.cloudaccount.id"),
        nullable=True,
    )
    parent: Mapped[Optional["DataSource"]] = relationship(
        remote_side="DataSource.id",
    )
    # written by the diworker AWS importer on every linked account found in a
    # root's CUR, so it is a plain column and not a foreign key: it records the
    # last import that saw this account, not a hierarchy that owns it.
    last_import_source_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    last_import_source_account_id: Mapped[str | None] = mapped_column(String, nullable=True)
    last_import_source: Mapped[Optional["DataSource"]] = relationship(
        primaryjoin=lambda: foreign(DataSource.last_import_source_id) == remote(DataSource.id),
        viewonly=True,
    )

    @property
    def resolved_parent(self) -> Optional["DataSource"]:
        """
        The datasource above this one in the datasource tree.

        Azure and GCP tenants declare their children with `parent_id` when
        OptScale creates them, so for those the parent is simply the tenant.
        AWS has no such mechanism: the link between a linked account and its
        root is only observed afterwards, when a root's CUR import finds the
        account in the report, and is recorded in `last_import_source_id`.

        A root that was soft deleted or that belongs to another organization is
        not something the caller can resolve, so it is reported as no parent.
        """
        if self.parent is not None:
            return self.parent
        if (self.type or "").lower() != CloudTypes.AWS_CNR.value:
            return None
        root = self.last_import_source
        if root is None or root.deleted_at != 0 or root.organization_id != self.organization_id:
            return None
        return root

    tags = relationship(
        Tag,
        primaryjoin=lambda: and_(
            foreign(Tag.resource_id) == DataSource.id,
            Tag.resource_type == TagResourceType.DATA_SOURCE,
            Tag.deleted_at.is_(None),
        ),
        viewonly=True,
        lazy="selectin",
    )


class ReportImport(Base, IDMixin):
    """A single billing report import run of a datasource."""

    __tablename__ = "reportimport"
    __table_args__ = {"schema": DB_SCHEMA}

    cloud_account_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey(f"{DB_SCHEMA}.cloudaccount.id"),
    )
    # stored as the name of the `ImportStates` enum: SCHEDULED, IN_PROGRESS, COMPLETED, FAILED
    state: Mapped[str] = mapped_column(String)
    state_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[int] = mapped_column(Integer)
    # 0 until the run leaves the state it was created in
    updated_at: Mapped[int] = mapped_column(Integer)
    deleted_at: Mapped[int] = mapped_column(Integer)

    @hybrid_property
    def created_at_dt(self) -> datetime:
        return datetime.fromtimestamp(self.created_at, tz=UTC)

    @created_at_dt.inplace.expression
    @classmethod
    def _created_at_dt_expr(cls):
        return func.from_unixtime(cls.created_at, type_=DateTime)

    @hybrid_property
    def updated_at_dt(self) -> datetime | None:
        if not self.updated_at:
            return None
        return datetime.fromtimestamp(self.updated_at, tz=UTC)

    @updated_at_dt.inplace.expression
    @classmethod
    def _updated_at_dt_expr(cls):
        # `nullif` keeps the SQL form in sync with the Python one: a run that was
        # never updated has no date rather than one at the Unix epoch.
        return func.from_unixtime(func.nullif(cls.updated_at, 0), type_=DateTime)


class Token(Base):
    __tablename__ = "token"
    __table_args__ = {"schema": AUTH_DB_SCHEMA}

    digest: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey(f"{AUTH_DB_SCHEMA}.user.id"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP)


class AuthUser(Base, IDMixin):
    __tablename__ = "user"
    __table_args__ = {"schema": AUTH_DB_SCHEMA}

    email: Mapped[str] = mapped_column(String(256))

    assignments: Mapped[list["Assignment"]] = relationship(
        "Assignment",
        back_populates="user",
    )

    @declared_attr
    def last_login(cls) -> Mapped[datetime | None]:
        return column_property(
            select(func.max(Token.created_at))
            .where(Token.user_id == cls.id)
            .correlate_except(Token)
            .scalar_subquery(),
            deferred=True,
        )


class Assignment(Base, IDMixin):
    __tablename__ = "assignment"
    __table_args__ = {"schema": AUTH_DB_SCHEMA}

    type_id: Mapped[int] = mapped_column(Integer)
    role_id: Mapped[int] = mapped_column(Integer)
    resource_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey(f"{AUTH_DB_SCHEMA}.user.id"))
    user: Mapped["AuthUser"] = relationship(back_populates="assignments")


class Invite(Base, IDMixin):
    __tablename__ = "invite"
    __table_args__ = {"schema": DB_SCHEMA}

    email: Mapped[str] = mapped_column(String(256))
    ttl: Mapped[int] = mapped_column(Integer)
    deleted_at: Mapped[int] = mapped_column(Integer)
