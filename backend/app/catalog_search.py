"""Optional catalog adapters. Results are leads for the normal page verifier."""

import json

from .config import settings
from .evidence import _plain, _read
from .reverse_search import source_url

OPENVERSE_URL = 'https://api.openverse.org/v1/images/'


def openverse(client, deadline, term):
    payload = json.loads(_read(client, OPENVERSE_URL, {'q': term, 'page_size': 6}, deadline, 350_000))
    rows = payload.get('results') if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError('Неверный формат ответа каталога Openverse')
    return [
        {'title': _plain(row.get('title'), 160), 'url': url, 'creator': _plain(row.get('creator'), 120)}
        for row in rows[:6] if isinstance(row, dict) and (url := source_url(row.get('foreign_landing_url'), reverse=True))
    ]


def catalog_adapters():
    return {'Openverse': openverse} if settings.openverse_search else {}
