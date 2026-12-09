from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict[str, str]:
    """Public liveness probe. Deliberately reveals nothing (no name, version or configuration)."""
    return {"status": "ok"}
