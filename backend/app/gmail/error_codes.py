"""The ONLY error codes that may be exposed by the API (``error_code`` of a run, ``last_error_code`` of the account).

A leaf module on purpose (no import): it is an explicit, reviewed list, not a regex and not derived at run time from
whatever is stored. Every entry is a fixed string written by our own code; nothing here comes from Google's text.
``tests/test_gmail_error_codes.py`` checks the list against the real producers, so a new code cannot be added to the
engine or the client without a conscious decision here.

Where each code is produced (inspected in J3c-1):

* Gmail client (``app.gmail.client.ERROR_CODES``, raised as ``GmailApiError`` and stored by the engine):
  ``invalid_grant``, ``client_misconfigured``, ``rate_limited``, ``google_unavailable``, ``network_error``,
  ``timeout``, ``api_forbidden``, ``not_found``, ``too_large``, ``invalid_response``, ``google_error``,
  ``scope_mismatch``. The thirteenth, ``history_expired``, is consumed by the engine (it triggers the window
  fallback) and is never stored, so it is deliberately NOT exposable.
* Sync engine (``app.services.gmail_sync_service``): ``interrupted`` (orphan sweep), ``partial``, ``cancelled``,
  ``account_changed``, ``token_undecryptable``, ``database_error`` and ``internal_error`` (any unexpected failure of
  a run: a fixed string, never the exception text).

The OAuth callback codes (``app.gmail.oauth.ERROR_CODES``, e.g. ``access_denied``) are NOT stored in any
``error_code`` column; they are only held in memory as the last OAuth result and are not covered by this list.
"""

CLIENT_ERROR_CODES = frozenset({
    "invalid_grant", "client_misconfigured", "rate_limited", "google_unavailable", "network_error", "timeout",
    "api_forbidden", "not_found", "too_large", "invalid_response", "google_error", "scope_mismatch",
})
ENGINE_ERROR_CODES = frozenset({
    "interrupted", "partial", "cancelled", "account_changed", "token_undecryptable", "database_error",
    "internal_error",
})
EXPOSABLE_ERROR_CODES = CLIENT_ERROR_CODES | ENGINE_ERROR_CODES
# Raised by the client but never stored (the engine consumes it): excluded on purpose.
NEVER_STORED_CLIENT_CODES = frozenset({"history_expired"})
