"""Optional catalog adapters. Results are leads for the normal page verifier."""

import json
import re
from datetime import UTC, datetime
from time import monotonic
from urllib.parse import urlsplit

from . import pixabay
from .config import settings
from .evidence import _license, _plain, _read
from .public_web import public_url
from .reverse_search import source_url
from .stock_api import adobe_stock, pexels

OPENVERSE_URL = 'https://api.openverse.org/v1/images/'
ARTIC_API = 'https://api.artic.edu/api/v1/artworks/search'
CLEVELAND_API = 'https://openaccess-api.clevelandart.org/api/artworks/'
MET_SEARCH = 'https://collectionapi.metmuseum.org/public/collection/v1.1/search'
MET_OBJECTS = 'https://collectionapi.metmuseum.org/public/collection/v1/objects'
CC0 = 'https://creativecommons.org/publicdomain/zero/1.0/'


def openverse(client, deadline, term):
    payload = json.loads(_read(client, OPENVERSE_URL, {'q': term, 'page_size': 6}, deadline, 350_000))
    rows = payload.get('results') if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError('Неверный формат ответа каталога Openverse')
    return [
        {'title': _plain(row.get('title'), 160), 'url': url, 'creator': _plain(row.get('creator'), 120)}
        for row in rows[:6] if isinstance(row, dict) and (url := source_url(row.get('foreign_landing_url'), reverse=True))
    ]


def searxng(client, deadline, term):
    base = urlsplit(settings.searxng_url)
    if base.scheme not in {'http', 'https'} or not base.hostname or base.username or base.query or base.fragment:
        raise ValueError('Некорректный адрес SearXNG')
    endpoint = settings.searxng_url.rstrip('/') + '/search'
    payload = json.loads(_read(client, endpoint, {'q': term, 'format': 'json'}, deadline, 420_000))
    rows = payload.get('results') if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError('Неверный формат ответа SearXNG')
    return [{'title': _plain(row.get('title'), 160), 'url': url}
            for row in rows[:8] if isinstance(row, dict) and (url := source_url(row.get('url'), reverse=True))]


def _museum_row(title, card, preview, author, identifier, provider, evidence_url):
    licence = _license({'extmetadata': {'LicenseUrl': {'value': CC0}}})
    return {'url': card, 'title': title, 'official_material': {
        'title': title, 'url': card, 'media_url': preview, 'author': author, 'asset_id': str(identifier),
        'license': licence, 'license_source': provider, 'provenance': 'official_catalog_api',
        'policy_url': evidence_url, 'checked_at': datetime.now(UTC).isoformat(timespec='seconds'),
        'evidence_scope': 'Права опубликованы вместе с конкретным изображением в API музея',
    }}


def cleveland(client, deadline, term):
    payload = json.loads(_read(client, CLEVELAND_API, {'q': term, 'limit': 3, 'has_image': 1}, deadline, 750_000))
    items = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError('Неверный формат ответа Cleveland Museum of Art')
    candidates = []
    for row in items[:3]:
        if not isinstance(row, dict) or row.get('share_license_status') != 'CC0':
            continue
        card = source_url(row.get('url'), reverse=True)
        images = row.get('images') or {}
        preview = public_url((images.get('web') or {}).get('url'))
        accession = row.get('accession_number')
        if not isinstance(accession, str) or not re.fullmatch(r'[a-z0-9.]+', accession, re.I) or not card or not preview:
            continue
        c, p = urlsplit(card), urlsplit(preview)
        if (c.scheme != 'https' or p.scheme != 'https'
                or c.hostname not in {'clevelandart.org', 'www.clevelandart.org'} or c.path != f'/art/{accession}'
                or p.hostname != 'openaccess-cdn.clevelandart.org' or p.path != f'/{accession}/{accession}_web.jpg'):
            continue
        artist = ', '.join(_plain(item.get('description'), 140) for item in (row.get('creators') or [])[:3]
                           if isinstance(item, dict) and item.get('role') == 'artist')
        candidates.append(_museum_row(_plain(row.get('title'), 180), card, preview, artist, accession,
                                      'Cleveland Museum of Art', CLEVELAND_API))
    return candidates


def art_institute(client, deadline, term):
    fields = 'id,title,artist_display,is_public_domain,image_id'
    payload = json.loads(_read(client, ARTIC_API, {'q': term, 'limit': 3, 'fields': fields}, deadline, 300_000))
    items = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError('Неверный формат ответа Art Institute of Chicago')
    candidates = []
    for row in items[:3]:
        if not isinstance(row, dict) or row.get('is_public_domain') is not True:
            continue
        identifier, image_id = row.get('id'), row.get('image_id')
        if not isinstance(identifier, int) or identifier <= 0 or not isinstance(image_id, str):
            continue
        if not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', image_id, re.I):
            continue
        card = f'https://www.artic.edu/artworks/{identifier}'
        preview = f'https://www.artic.edu/iiif/2/{image_id}/full/843,/0/default.jpg'
        candidates.append(_museum_row(_plain(row.get('title'), 180), card, preview, _plain(row.get('artist_display'), 160),
                                      identifier, 'Art Institute of Chicago', ARTIC_API))
    return candidates


def met_museum(client, deadline, term):
    query = {'q': term, 'limit': 3, 'hasImages': 'true'}
    payload = json.loads(_read(client, MET_SEARCH, query, deadline, 100_000))
    ids = payload.get('objectIDs') if isinstance(payload, dict) else None
    if ids is None:
        return []
    if not isinstance(ids, list):
        raise ValueError('Неверный формат ответа The Met')
    candidates = []
    for identifier in ids[:3]:
        if monotonic() >= deadline:
            break
        if not isinstance(identifier, int) or identifier <= 0:
            continue
        endpoint = f'{MET_OBJECTS}/{identifier}'
        row = json.loads(_read(client, endpoint, None, deadline, 350_000))
        if not isinstance(row, dict) or row.get('objectID') != identifier or row.get('isPublicDomain') is not True:
            continue
        card = public_url(row.get('objectURL'))
        preview = public_url(row.get('primaryImageSmall'))
        if not card or not preview:
            continue
        c, p = urlsplit(card), urlsplit(preview)
        if (c.scheme != 'https' or p.scheme != 'https' or c.hostname != 'www.metmuseum.org'
                or c.path != f'/art/collection/search/{identifier}' or p.hostname != 'images.metmuseum.org'
                or not p.path.startswith('/CRDImages/')):
            continue
        candidates.append(_museum_row(_plain(row.get('title'), 180), card, preview, _plain(row.get('artistDisplayName'), 160),
                                      identifier, 'The Metropolitan Museum of Art', endpoint))
    return candidates


def pixabay_search(client, deadline, term):
    results = []
    for row in pixabay.lookup(client, deadline, term=term):
        if not (media := public_url(row.get('webformatURL'))):
            continue
        item = pixabay.material(row) | {'media_url': media, 'license_source': 'Pixabay API',
                                       'asset_id': str(row.get('id')), 'provenance': 'official_catalog_api'}
        results.append({'title': item['title'], 'url': item['url'], 'official_material': item})
    return results



def catalog_adapters():
    return {name: search for name, search, enabled in (
        ('SearXNG', searxng, bool(settings.searxng_url)),
        ('Cleveland Museum of Art', cleveland, settings.museum_search),
        ('The Metropolitan Museum of Art', met_museum, settings.museum_search),
        ('Art Institute of Chicago', art_institute, settings.museum_search),
        ('Openverse', openverse, settings.openverse_search),
        ('Pixabay API', pixabay_search, bool(settings.pixabay_api_key.get_secret_value())),
        ('Pexels API', pexels, bool(settings.pexels_api_key.get_secret_value())),
        ('Adobe Stock API', adobe_stock, bool(settings.adobe_stock_api_key.get_secret_value())),
    ) if enabled}
