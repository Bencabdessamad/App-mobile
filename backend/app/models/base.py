import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import MetaData, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .types import UTCDateTime

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def utcnow() -> datetime:
    return datetime.now(UTC)


def values_in(column: str, enum: type[StrEnum]) -> str:
    """SQL fragment for a CHECK constraint restricting a column to enum values."""
    return f"{column} IN ({', '.join(repr(m.value) for m in enum)})"


class UUIDPrimaryKey:
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)


class CreatedAtMixin:
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, nullable=False, index=True
    )


def json_shape(column: str, kind: str, *, nullable: bool = True) -> str:
    """SQL fragment: the column holds a JSON ``array`` or ``object`` (and never the JSON literal null).

    ``CASE`` guards ``json_type`` so malformed text yields a plain CHECK failure instead of an error.
    """
    shape = f"CASE WHEN json_valid({column}) THEN json_type({column}) = '{kind}' ELSE 0 END"
    return f"({column} IS NULL OR {shape})" if nullable else shape
