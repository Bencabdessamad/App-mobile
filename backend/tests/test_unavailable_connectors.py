import asyncio

import pytest

from app.connectors import ConnectorRegistry, ProviderNotAvailableError
from app.connectors.unavailable import IndeedConnector, LinkedInConnector


@pytest.mark.parametrize("cls", [LinkedInConnector, IndeedConnector])
def test_unavailable_providers_explain_and_never_return_data(cls: type) -> None:
    c = cls()
    st = c.status()
    assert (st.available, st.configured) == (False, False)
    assert st.reason and "official API" in st.reason and "Scraping is not implemented" in st.reason
    with pytest.raises(ProviderNotAvailableError):
        asyncio.run(c.fetch_jobs())
    with pytest.raises(ProviderNotAvailableError):
        c.normalize_job({"id": 1})
    assert c.capabilities == frozenset()


def test_registry_active_excludes_unavailable_and_rejects_duplicates() -> None:
    registry = ConnectorRegistry([LinkedInConnector(), IndeedConnector()])
    assert registry.active() == []
    assert registry.get("LinkedIn") is not None and registry.get("nope") is None
    with pytest.raises(ValueError):
        registry.register(LinkedInConnector())
