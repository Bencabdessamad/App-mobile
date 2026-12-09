from .base import UnavailableConnector

_COMMON = (
    "No official API, authorised partner integration or permitted data feed is "
    "configured. Scraping is not implemented: it would bypass the provider's terms, "
    "authentication and anti-bot protections. This provider can be activated once an "
    "authorised integration is available."
)


class LinkedInConnector(UnavailableConnector):
    source_name = "linkedin"
    display_name = "LinkedIn"
    reason = _COMMON


class IndeedConnector(UnavailableConnector):
    source_name = "indeed"
    display_name = "Indeed"
    reason = _COMMON
