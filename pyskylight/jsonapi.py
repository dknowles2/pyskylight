"""Read JSON:API documents and convert them to dataclasses.

The Skylight API returns JSON:API-style documents::

    {
        "data": {"type": "list", "id": "1", "attributes": {...}, "relationships": {...}},
        "included": [{"type": "list_item", "id": "2", "attributes": {...}}],
        "meta": {...},
    }

This module converts them to frozen dataclasses. Skylight does not publish a
schema, and the API can send attributes that pyskylight does not know. For this
reason, each model keeps the original resource dict. Use ``obj.attributes`` to
read any attribute.
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime
from types import UnionType
from typing import Any, TypeVar, Union, get_args, get_origin, get_type_hints

_UNION_TYPES: tuple[Any, ...] = (Union, UnionType)

__all__ = [
    "ApiObject",
    "Document",
    "ALIAS",
    "RELATIONSHIP",
    "RELATIONSHIPS",
    "alias",
    "relationship",
    "relationships",
]

#: ``field(metadata=...)`` key: the name of the JSON attribute, if it is not the field name.
ALIAS = "pyskylight.alias"
#: ``field(metadata=...)`` key: read the id from a relationship to one resource.
RELATIONSHIP = "pyskylight.relationship"
#: ``field(metadata=...)`` key: read the ids from a relationship to many resources.
RELATIONSHIPS = "pyskylight.relationships"

T = TypeVar("T", bound="ApiObject")


def alias(name: str) -> dict[str, str]:
    """Read a dataclass field from a JSON attribute with a different name."""
    return {ALIAS: name}


def relationship(name: str) -> dict[str, str]:
    """Read a dataclass field from the id in a relationship to one resource."""
    return {RELATIONSHIP: name}


def relationships(name: str) -> dict[str, str]:
    """Read a dataclass field from the ids in a relationship to many resources."""
    return {RELATIONSHIPS: name}


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _decode(hint: Any, value: Any) -> Any:
    """Convert ``value`` to the type ``hint``, if possible.

    This function does not raise an exception for bad data. Skylight does not
    publish a schema, so an unexpected type must not make the full request fail.
    A number or date that cannot be converted becomes ``None``. Most other
    unexpected values are returned unchanged.
    """
    if value is None:
        return None

    origin = get_origin(hint)
    if origin in _UNION_TYPES:
        args = [a for a in get_args(hint) if a is not type(None)]
        if len(args) == 1:
            return _decode(args[0], value)
        return value
    if origin in (list, tuple, set):
        item_args = get_args(hint)
        item_hint = item_args[0] if item_args else Any
        if not isinstance(value, (list, tuple)):
            return value
        return [_decode(item_hint, item) for item in value]
    if origin is dict:
        return value

    if hint is Any or hint is None:
        return value
    if hint is bool:
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes")
        return bool(value)
    if hint is int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    if hint is float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if hint is str:
        return value if isinstance(value, str) else str(value)
    if hint is datetime:
        return _parse_datetime(value)
    if hint is date:
        return _parse_date(value)
    if isinstance(hint, type) and issubclass(hint, ApiObject):
        return hint.from_resource(value)
    return value


def _rel_data(resource: dict[str, Any], name: str) -> Any:
    rel = (resource.get("relationships") or {}).get(name) or {}
    return rel.get("data")


@dataclasses.dataclass(frozen=True, kw_only=True)
class ApiObject:
    """Base class for JSON:API resources.

    Attributes:
        id: The JSON:API resource id. This is always a string, even if the value
            is a number.
        raw: The original resource dict. It includes attributes that have no
            field in the model.
    """

    id: str
    raw: dict[str, Any] = dataclasses.field(repr=False, compare=False, default_factory=dict)

    @property
    def attributes(self) -> dict[str, Any]:
        """The original ``attributes``, including keys that have no field in the model."""
        return self.raw.get("attributes") or {}

    @classmethod
    def from_resource(cls: type[T], resource: dict[str, Any]) -> T:
        """Create an instance from one JSON:API resource object."""
        attributes = resource.get("attributes") or {}
        hints = get_type_hints(cls)
        kwargs: dict[str, Any] = {
            "id": str(resource.get("id", "")),
            "raw": resource,
        }
        for field in dataclasses.fields(cls):
            if field.name in ("id", "raw"):
                continue
            hint = hints.get(field.name, Any)
            if (rel := field.metadata.get(RELATIONSHIP)) is not None:
                data = _rel_data(resource, rel)
                kwargs[field.name] = str(data["id"]) if isinstance(data, dict) else None
                continue
            if (rel := field.metadata.get(RELATIONSHIPS)) is not None:
                data = _rel_data(resource, rel)
                kwargs[field.name] = (
                    [str(d["id"]) for d in data if isinstance(d, dict)]
                    if isinstance(data, list)
                    else []
                )
                continue
            key = field.metadata.get(ALIAS, field.name)
            if key in attributes:
                kwargs[field.name] = _decode(hint, attributes[key])
            elif field.default is dataclasses.MISSING and (
                field.default_factory is dataclasses.MISSING  # type: ignore[misc]
            ):
                kwargs[field.name] = None
        return cls(**kwargs)

    @classmethod
    def from_document(cls: type[T], document: Any) -> list[T]:
        """Create a list of instances from a JSON:API document's ``data``."""
        return [cls.from_resource(r) for r in Document(document).data_list]

    @classmethod
    def one_from_document(cls: type[T], document: Any) -> T:
        """Create one instance from a JSON:API document's ``data``."""
        data = Document(document).data
        if not isinstance(data, dict):
            raise ValueError("document has no primary resource object")
        return cls.from_resource(data)


class Document:
    """A JSON:API document."""

    def __init__(self, payload: Any) -> None:
        self.payload: dict[str, Any] = payload if isinstance(payload, dict) else {}

    @property
    def data(self) -> Any:
        """The ``data`` value: a resource, a list, or ``None``."""
        return self.payload.get("data")

    @property
    def data_list(self) -> list[dict[str, Any]]:
        """The ``data`` value, always as a list of resource objects."""
        data = self.data
        if isinstance(data, list):
            return [d for d in data if isinstance(d, dict)]
        if isinstance(data, dict):
            return [data]
        return []

    @property
    def included(self) -> list[dict[str, Any]]:
        """The related resources in ``included``."""
        value = self.payload.get("included")
        return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []

    @property
    def meta(self) -> dict[str, Any]:
        """The ``meta`` object of the document."""
        value = self.payload.get("meta")
        return value if isinstance(value, dict) else {}

    def included_of(self, resource_type: str) -> list[dict[str, Any]]:
        """Return all included resources that have this JSON:API ``type``."""
        return [r for r in self.included if r.get("type") == resource_type]

    def find_included(self, resource_type: str, resource_id: str) -> dict[str, Any] | None:
        """Find one included resource by its type and id."""
        for resource in self.included:
            if resource.get("type") == resource_type and str(resource.get("id")) == str(
                resource_id
            ):
                return resource
        return None
