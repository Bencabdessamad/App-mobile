from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import AfterValidator, AwareDatetime, BaseModel

from app.gmail.error_codes import EXPOSABLE_ERROR_CODES


def safe_code(value: object) -> str | None:
    """Return ``value`` only if it is EXACTLY one of the error codes our own code can store (see
    ``app.gmail.error_codes``); anything else (unknown, malformed, a message, a token, a non-string) becomes None."""
    return value if isinstance(value, str) and value in EXPOSABLE_ERROR_CODES else None


def reject_null_fields(model: BaseModel, non_nullable: tuple[str, ...]) -> None:
    """In PATCH payloads, a field may be omitted but not explicitly set to null."""
    for name in non_nullable:
        if name in model.model_fields_set and getattr(model, name) is None:
            raise ValueError(f"{name} cannot be null")


def dump_for_db(model: BaseModel, **kwargs: Any) -> dict[str, Any]:
    """JSON-mode dump (enums -> str, URLs -> str) keeping UUIDs/datetimes native."""
    data = model.model_dump(**kwargs)
    return {k: (v.value if hasattr(v, "value") else v) for k, v in data.items()}


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


# Timezone-aware datetime, normalised to UTC. Naive input is rejected (422);
# output is serialised as ISO 8601 with a UTC designator (e.g. 2026-01-01T10:00:00Z).
UTCDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]


def blank_to_none(value: object) -> object:
    """Treat empty / whitespace-only strings as 'not provided'."""
    if isinstance(value, str) and not value.strip():
        return None
    return value
