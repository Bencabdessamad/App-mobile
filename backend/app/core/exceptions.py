class NotFoundError(Exception):
    def __init__(self, entity: str, entity_id: object) -> None:
        super().__init__(f"{entity} {entity_id} not found")


class ConflictError(Exception):
    pass


class InvalidRequestError(Exception):
    """The request is well-formed but cannot be honoured (e.g. unknown source)."""
