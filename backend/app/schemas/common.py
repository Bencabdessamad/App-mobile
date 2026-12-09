from typing import Any

from pydantic import BaseModel


def reject_null_fields(model: BaseModel, non_nullable: tuple[str, ...]) -> None:
    """In PATCH payloads, a field may be omitted but not explicitly set to null."""
    for name in non_nullable:
        if name in model.model_fields_set and getattr(model, name) is None:
            raise ValueError(f"{name} cannot be null")


def dump_for_db(model: BaseModel, **kwargs: Any) -> dict[str, Any]:
    """JSON-mode dump (enums -> str, URLs -> str) keeping UUIDs/datetimes native."""
    data = model.model_dump(**kwargs)
    return {k: (v.value if hasattr(v, "value") else v) for k, v in data.items()}
