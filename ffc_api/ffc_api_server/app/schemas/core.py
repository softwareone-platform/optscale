from __future__ import annotations

import dataclasses
import datetime
import types
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict
from pydantic.fields import FieldInfo

from ffc_api.ffc_api_server.app.db.models.ffc import Base
from ffc_api.ffc_api_server.app.db.models.optscale import Base as OptScaleBase


def convert_model_to_schema[M: Base | OptScaleBase, S: BaseModel](
    schema_cls: type[S], db_model: M, **override_attributes: Any
) -> S:
    """
    Converts (Serialize) an SQLAlchemy model instance (`db_model`) into a
    Pydantic schema (`schema_cls`).
    If the given schema has an "events" field to track audit events, they will be
    added to the generated schema that will be returned to the caller.
    This function also allows including attributes to the generated output schema.


    Args:
        - schema_cls (Type[S]): The target Pydantic schema class. If a class does not inherit
            from BaseModel, it cannot be used as S.

        - db_model (M): The SQLAlchemy model instance. If a class does not inherit from Base,
            it cannot be used as M

        - override_attributes (Any): Fields to override in the schema.

    Returns:
        S: An instance of `schema_cls` with the converted data.

    """
    schema_data = extract_fields_from_model(schema_cls, db_model, list(override_attributes.keys()))
    if "events" not in schema_cls.model_fields:
        # IF "events" is not in the dictionary containing all the schema’s fields, no additional
        # processing is needed. Just returns an instance of schema_cls with the
        # fields extracted from the db_model and any user provided attributes to override.
        return schema_cls(**schema_data, **override_attributes)

    # NOTE: This is a hack, ideally this behavior should be handled by the models,
    #       but to do it properly we need to spend more time in learning how pydantic
    #       works and possibly do quite a lot of refactoring of our schemas

    events_schema_cls = schema_cls.model_fields["events"].annotation
    # IF "events" exists, we're going to create an instance of AuditEventsSchema
    # extract field values from db_model that match schema_cls, not considering the
    # override_attributes fields, if any.
    events = extract_events(db_model=db_model, events_schema_cls=events_schema_cls)  # type: ignore
    return schema_cls(**schema_data, events=events, **override_attributes)


def convert_dict_to_schema[S: BaseModel](
    schema_cls: type[S], data: dict[str, Any], **override_attributes: Any
) -> S:
    """
    Converts a raw dict (e.g. a rest_api / auth response body) into a Pydantic schema,
    keeping only the keys declared on the schema so `extra="forbid"` is not triggered.
    """
    schema_data = {
        field_name: data[field_name]
        for field_name in schema_cls.model_fields
        if field_name in data and field_name not in override_attributes
    }
    return schema_cls(**schema_data, **override_attributes)


def extract_events[M: Base | OptScaleBase, S: BaseModel](
    db_model: M, events_schema_cls: type[S]
) -> BaseModel:
    """
    Extracts events of type AuditFieldSchema from an SQLAlchemy model instance

    Args:
        db_model (M): The SQLAlchemy model instance.
        events_schema_cls (type[S]): The target schema containing `events` to extract.

    Returns:
        BaseModel: An instance of `AuditEventsSchema` with extracted event data.
    """
    schema_values: dict[str, AuditFieldSchema | None] = {}
    for field_name, field_info in events_schema_cls.model_fields.items():
        event_field_schema_cls = resolve_field_type(field_info.annotation)

        if not issubclass(event_field_schema_cls, AuditFieldSchema):  # type: ignore
            raise TypeError(f"Unsupported schema type: {event_field_schema_cls}")

        at_value = getattr(db_model, f"{field_name}_at", None)

        schema_values[field_name] = (
            event_field_schema_cls(at=at_value) if at_value else None  # type: ignore
        )
    return events_schema_cls(**schema_values)


def resolve_field_type(field_info: Any) -> BaseModel:
    """
    This function resolves the actual field type from a Pydantic model annotation,
    ensuring the correct type handling with nullable, optional, fields.
    Schemas might have optional fields and the events field might be Null.

    Args:
        field_info (Any): The field annotation from a Pydantic model instance.

    Returns:
        BaseSchema: The resolved field type, without Optional or Union
    Raises:
        TypeError: If the given field type is not an acceptable type.
    """
    event_field_schema_cls = field_info
    if isinstance(event_field_schema_cls, types.UnionType):
        non_none_types = [t for t in event_field_schema_cls.__args__ if t != types.NoneType]

        if len(non_none_types) != 1:
            raise TypeError(f"Unsupported union type: {event_field_schema_cls.__args__}")

        event_field_schema_cls = non_none_types[0]
    return event_field_schema_cls


def convert_schema_to_model[M: Base | OptScaleBase, S: BaseModel](
    schema: S, model_cls: type[M]
) -> M:
    """
    Converts a Pydantic schema instance to an ORM model instance.

    This function ensures that only fields present in the ORM model are
    passed to it,preventing errors caused by extra fields.
    """
    # extract data from the schema. This will return a dict
    schema_data = schema.model_dump(exclude_unset=True)
    # filter out all the fields that are not in the ORM model
    dbmodel_fields = {key: value for key, value in schema_data.items() if hasattr(model_cls, key)}
    # create an instance of the ORM model
    return model_cls(**dbmodel_fields)


@dataclasses.dataclass(frozen=True)
class ModelSource:
    """
    Annotation to read a schema field from a differently named model attribute.

    Use it when the value a schema exposes is computed by the model instead of
    being one of its columns, e.g.
    `parent: Annotated[DataSourceBase | None, ModelSource("resolved_parent")]`.
    """

    attribute: str


def model_attribute_for(field_name: str, field_info: FieldInfo) -> str:
    """The model attribute a schema field is read from, see `ModelSource`."""
    for annotation in field_info.metadata:
        if isinstance(annotation, ModelSource):
            return annotation.attribute
    return field_name


def extract_fields_from_model[M: Base | OptScaleBase, S: BaseModel](
    schema_cls: type[S], db_model: M, excluded_fields: list[str]
) -> dict[str, Any]:
    """
    This function iterates through the fields defined in the Pydantic schema (`schema_cls`),
    retrieves the corresponding values from the database model (`db_model`), and returns
    a dictionary with the extracted field values.
    Any fields listed in `excluded_fields` or not present in `db_model`are ignored.
    Fields annotated with `ModelSource` are read from the attribute it names.
    This function ensures that only fields present in the Pydantic model are included
    in the returned dictionary.

    """
    extracted: dict[str, Any] = {}
    for field_name, field_info in schema_cls.model_fields.items():
        if field_name in excluded_fields:
            continue
        attribute = model_attribute_for(field_name, field_info)
        if hasattr(db_model, attribute):
            extracted[field_name] = getattr(db_model, attribute)
    return extracted


class BaseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")


class IdSchema(BaseSchema):
    id: str


class UUIDSchema(BaseSchema):
    id: uuid.UUID


class AuditFieldSchema(BaseSchema):
    at: datetime.datetime


class AuditEventsSchema(BaseSchema):
    created: AuditFieldSchema
    updated: AuditFieldSchema
    deleted: AuditFieldSchema | None = None


class CommonEventsSchema(BaseSchema):
    events: AuditEventsSchema
