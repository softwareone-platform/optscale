from __future__ import annotations

from collections.abc import Sequence

from fastapi import Query
from fastapi_pagination import create_page, resolve_params
from fastapi_pagination.bases import AbstractPage, AbstractParams, RawParams
from fastapi_pagination.limit_offset import LimitOffsetPage as _LimitOffsetPage
from fastapi_pagination.types import GreaterEqualZero
from pydantic import BaseModel
from sqlalchemy import ColumnExpressionArgument
from sqlalchemy.orm.interfaces import ORMOption
from sqlalchemy.sql.selectable import Select

from ffc_api.ffc_api_server.app.db.handlers import ReadOnlyHandler, ReadWriteHandler
from ffc_api.ffc_api_server.app.db.models.ffc import Base, TimestampMixin
from ffc_api.ffc_api_server.app.db.models.optscale import Base as OptScaleBase
from ffc_api.ffc_api_server.app.schemas.core import BaseSchema, convert_model_to_schema


class LimitOffsetParams(BaseModel, AbstractParams):
    limit: int = Query(50, ge=0, le=100, description="Page size limit")
    offset: int = Query(0, ge=0, description="Page offset")

    def to_raw_params(self) -> RawParams:
        return RawParams(
            limit=self.limit,
            offset=self.offset,
        )


class LimitOffsetPage[S: BaseSchema](_LimitOffsetPage[S]):
    limit: GreaterEqualZero | None

    __params_type__ = LimitOffsetParams  # type: ignore


async def paginate[M: Base | OptScaleBase, S: BaseSchema](
    handler: ReadOnlyHandler[M] | ReadWriteHandler[M],
    schema_cls: type[S],
    *,
    base_query: Select | None = None,
    where_clauses: Sequence[ColumnExpressionArgument] | None = None,
    page_options: list[ORMOption] | None = None,
    order_by: Sequence[ColumnExpressionArgument] | None = None,
    unique: bool = False,
) -> AbstractPage[S]:
    """
    This function queries a database model (M) using a ModelHandler.
    It applies optional filtering (extra_conditions) and query options (options).
    It then serializes the results into a schema (S) and returns
    a paginated response in the form of AbstractPage[S].

    `order_by` overrides the default ordering of the model. Any `order_by(...)`
    RQL expression carried by `base_query` still takes precedence over it, as the
    ordering applied here is appended to the one already on the query.
    """
    params: LimitOffsetParams = resolve_params()
    total = await handler.count(base_query=base_query, where_clauses=where_clauses)
    items: Sequence[M] = []
    if params.limit > 0:
        if order_by is None:
            order_by = [
                handler.model_cls.id
                if not issubclass(handler.model_cls, TimestampMixin)
                else handler.model_cls.updated_at.desc()  # type: ignore
            ]
        items = await handler.query_db(
            base_query=base_query,
            limit=params.limit,
            offset=params.offset,
            where_clauses=where_clauses,
            options=page_options,
            order_by=order_by,
            unique=unique,
        )

    return create_page(
        [convert_model_to_schema(schema_cls, item) for item in items],
        params=params,
        total=total,
    )
