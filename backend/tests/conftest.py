import pytest

from app.config import settings


@pytest.fixture(autouse=True)
def offline_catalogs(monkeypatch):
    # Existing isolated tests stand in for Wikimedia and the reverse engines.
    # Keep the optional public service offline unless a test supplies its adapter.
    monkeypatch.setattr(settings, 'openverse_search', False)
    monkeypatch.setattr(settings, 'museum_search', False)
