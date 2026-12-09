"""The Google OAuth redirect target: the ONLY public route besides /health.

It carries no API token (a browser redirect cannot), so it is protected by, in this order:

1. the real TCP peer must be loopback (IPv4 or IPv6) - the browser is on the machine hosting the backend;
   any proxy/forwarding header, or a ``Host`` that is not the registered redirect host, is refused outright
   (forwarding headers are NEVER taken as proof of loopback: a request carrying one is rejected);
2. a single-use ``state`` bound to the one pending flow (constant-time comparison, expiry);
3. PKCE S256 at the token exchange (the verifier never leaves the server).

Answers are static HTML with no script and no external resource. No parameter is ever echoed back.
"""
import html
import ipaddress
import logging
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from starlette.datastructures import QueryParams

from app.api.deps import DbSession, get_gmail_service
from app.core.config import get_settings
from app.gmail.oauth import MAX_CODE_LENGTH
from app.services.gmail_connection_service import GmailConnectionService

logger = logging.getLogger(__name__)

router = APIRouter(tags=["gmail"], include_in_schema=False)

# Present on any request that went through (or claims to have gone through) a proxy.
FORWARDING_HEADERS = frozenset({
    "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port",
    "x-real-ip", "x-client-ip", "x-original-forwarded-for", "true-client-ip", "cf-connecting-ip",
    "via", "x-forwarded-server", "x-envoy-external-address",
})

PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                               "form-action 'none'; frame-ancestors 'none'",
}
MESSAGES = {
    "connected": "Gmail is connected. You can close this tab.",
    "invalid_state": "This link is invalid, expired or already used. Start the connection again.",
    "access_denied": "Access was not granted. Nothing was stored.",
    "scope_mismatch": "The permissions granted differ from the read-only access requested. Nothing was stored "
                      "and the access was revoked.",
    "account_mismatch": "This Google account is not the expected one. Nothing was stored and the access "
                        "was revoked.",
    "already_connected": "A Gmail account is already connected. Disconnect it first.",
    "client_misconfigured": "The Google OAuth client is misconfigured (client id/secret).",
    "redirect_uri_mismatch": "The redirect URI does not match the one registered in Google Cloud Console.",
    "gmail_api_forbidden": "Google refused the Gmail API request (is the Gmail API enabled in the project?).",
    "google_unavailable": "Google could not be reached. Start the connection again later.",
}
DEFAULT_ERROR = "The connection failed. Nothing was stored. Start the connection again."


def is_loopback_peer(host: str | None) -> bool:
    """True only for a literal loopback IP (v4, v6, or v4-mapped v6). Names such as 'localhost' never match:
    the ASGI server reports the numeric peer address."""
    if not host:
        return False
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def require_local_browser(request: Request) -> bool:
    """Dependency (overridable in tests): is this request a direct, same-machine browser request?"""
    client = request.scope.get("client")
    if not client or not is_loopback_peer(client[0]):
        return False
    if any(name.decode("latin-1").lower() in FORWARDING_HEADERS for name, _ in request.scope["headers"]):
        return False
    expected_host = urlsplit(get_settings().gmail_oauth_redirect_uri).netloc.lower()
    hosts = [v.decode("latin-1").lower() for k, v in request.scope["headers"] if k == b"host"]
    return hosts == [expected_host]  # also a DNS-rebinding guard


def _single(params: QueryParams, name: str) -> tuple[str | None, bool]:
    values = params.getlist(name)
    return (values[0] if len(values) == 1 else None), len(values) > 1


def _page(ok: bool, code: str) -> HTMLResponse:
    message = html.escape(MESSAGES.get(code, DEFAULT_ERROR))
    reference = "" if ok else f'<p class="ref">Reference: {html.escape(code)}</p>'
    body = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="robots" content="noindex">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>JobHunter</title>'
        "<style>body{font:16px system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem}"
        ".ref{color:#666;font-size:.85rem}</style></head><body>"
        f"<h1>JobHunter</h1><p>{message}</p>{reference}</body></html>"
    )
    return HTMLResponse(body, status_code=200 if ok else 400, headers=PAGE_HEADERS)


@router.get("/gmail/oauth/callback", response_class=HTMLResponse)
async def oauth_callback(
    request: Request,
    db: DbSession,
    service: Annotated[GmailConnectionService, Depends(get_gmail_service)],
    local: Annotated[bool, Depends(require_local_browser)],
) -> HTMLResponse:
    if not local:
        logger.warning("gmail oauth: callback refused (not a direct loopback browser request)")
        return _page(False, "invalid_state")
    # Parameters are read by hand (no FastAPI validation): a 422 would echo the offending value.
    params = request.query_params
    state, state_repeated = _single(params, "state")
    code, code_repeated = _single(params, "code")
    error, error_repeated = _single(params, "error")
    if state_repeated or code_repeated or error_repeated or (code and len(code) > MAX_CODE_LENGTH):
        return _page(False, "invalid_state")
    outcome = await service.complete_callback(db, state=state, code=code, error=error)
    return _page(outcome.ok, outcome.code)
