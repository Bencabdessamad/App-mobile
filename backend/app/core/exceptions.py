class NotFoundError(Exception):
    def __init__(self, entity: str, entity_id: object) -> None:
        super().__init__(f"{entity} {entity_id} not found")


class ConflictError(Exception):
    pass
