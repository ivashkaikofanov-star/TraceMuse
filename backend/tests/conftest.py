import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

# Set before Pydantic reads the operator's configuration.
TEST_DATA = TemporaryDirectory(prefix='tracemuse-tests-')
os.environ['DATABASE_PATH'] = str(Path(TEST_DATA.name) / 'tests.sqlite3')
os.environ.update(AI_PROVIDER='deepseek', APP_ENV='development', MAI_TLS_VERIFY='true', EXTERNAL_API_CA_FILE='')
for key in ('MAI_API_KEY', 'DEEPSEEK_API_KEY', 'PIXABAY_API_KEY', 'PEXELS_API_KEY', 'ADOBE_STOCK_API_KEY',
            'SAUCENAO_API_KEY', 'BRIGHT_DATA_PROXY_USER', 'BRIGHT_DATA_PROXY_PASSWORD'):
    os.environ[key] = ''

from app.config import settings

os.environ.pop('AI_PROVIDER', None)


@pytest.fixture(autouse=True)
def offline_catalogs(monkeypatch):
    # Existing isolated tests stand in for Wikimedia and the reverse engines.
    # Keep the optional public service offline unless a test supplies its adapter.
    monkeypatch.setattr(settings, 'openverse_search', False)
    monkeypatch.setattr(settings, 'museum_search', False)
