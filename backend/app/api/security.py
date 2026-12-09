"""Single personal API token (JobHunter has exactly one user).

* The token comes from the ``API_ACCESS_TOKEN`` environment variable only.
* It is read from the ``Authorization: Bearer`` header only (never from the URL, which ends up in logs).
* Fail closed: without a configured token every private route answers 503, it never opens up.
* A wrong, malformed or missing token gives the same 401, so nothing distinguishes the cases.
"""

import hashlib
import hmac
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status

from app.core.config import Settings, get_settings

def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing API token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()  # equal length: no length side channel


def require_api_token(
    settings: Annotated[Settings, Depends(get_settings)],
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = settings.api_access_token
    if expected is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="API token not configured")
    scheme, _, supplied = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not supplied.strip():
        raise _unauthorized()
    if not hmac.compare_digest(_digest(supplied.strip()), _digest(expected.get_secret_value())):
        raise _unauthorized()
