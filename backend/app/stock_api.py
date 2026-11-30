"""Optional official stock APIs. API records still require a visual match."""

import json
import re
from datetime import UTC, datetime
from time import monotonic
from urllib.parse import urlsplit

import httpx

from .config import settings
from .evidence import HTTP_HEADERS, _plain, _read
from .license_evidence import _bank_rule
from .public_web import public_url
from .stock_sources import card_identity, catalog_conditions, media_identity

ADOBE_ENDPOINT = 'https://stock.adobe.io/Rest/Media/1/Search/Files'
ADOBE_LOOKUP = 'https://stock.adobe.io/Rest/Media/1/Files'
PEXELS_ENDPOINT = 'https://api.pexels.com/v1'


def _record(card, media, evidence, title, author, identifier, origin):
    return {'url': card, 'title': title, 'official_material': {
        'url': card, 'media_url': media, 'title': title, 'author': author, 'asset_id': str(identifier),
        'license': evidence['license'], 'license_source': origin, 'provenance': 'official_catalog_api',
        'evidence_scope': 'Карточка и превью опубликованы в одной записи API',
        'checked_at': datetime.now(UTC).isoformat(timespec='seconds'),
    }}


def pexels(_client, deadline, term, *, image_id=None):
    key = settings.pexels_api_key.get_secret_value().strip()
    if not key or (image_id is not None and not re.fullmatch(r'[1-9]\d{1,15}', image_id)):
        return []
    with httpx.Client(headers={**HTTP_HEADERS, 'Authorization': key}, follow_redirects=False) as client:
        url = f'{PEXELS_ENDPOINT}/photos/{image_id}' if image_id else f'{PEXELS_ENDPOINT}/search'
        params = None if image_id else {'query': term, 'per_page': 5}
        payload = json.loads(_read(client, url, params, deadline, 350_000))
    rows = [payload] if image_id else payload.get('photos') if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError('Неожиданный ответ Pexels API')
    found = []
    for row in rows[:5]:
        if not isinstance(row, dict) or not isinstance(row.get('id'), int):
            continue
        photo = row['id']
        if image_id and str(photo) != image_id:
            continue
        card = public_url(row.get('url'))
        previews = row.get('src') or {}
        media = public_url(previews.get('large'))
        if not card or not media:
            continue
        if not re.fullmatch(rf'/(?:[a-z-]+/)?photo/[^/]*?-{photo}/?', urlsplit(card).path):
            continue
        evidence = _bank_rule(card, media, image_primary=True, page_data=b'', declarations=[])
        if evidence.get('license', {}).get('kind') != 'pexels':
            continue
        found.append(_record(card, media, evidence, _plain(row.get('alt'), 160) or f'Pexels {photo}',
                             _plain(row.get('photographer'), 140), photo, 'Pexels API'))
    return found


def adobe_stock(_client, deadline, term='', *, image_id=None, image_data=None):
    key = settings.adobe_stock_api_key.get_secret_value().strip()
    if not key:
        return []
    if not image_id and (match := re.fullmatch(r'adobe\s+stock\s+([1-9]\d{4,15})', term, re.I)):
        image_id = match[1]
    if image_id and not re.fullmatch(r'[1-9]\d{4,15}', image_id):
        return []
    headers = {**HTTP_HEADERS, 'x-api-key': key, 'X-Product': 'TraceMuse/0.2'}
    fields = ['id', 'title', 'creator_name', 'details_url', 'thumbnail_1000_url', 'thumbnail_url', 'content_type']
    params = {'locale': 'en_US', 'search_parameters[limit]': 5, 'result_columns[]': fields}
    with httpx.Client(headers=headers, follow_redirects=False) as client:
        if image_data:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            timeout = httpx.Timeout(remaining, connect=min(remaining, settings.web_connect_timeout))
            suffix, mime = ('png', 'image/png') if image_data.startswith(b'\x89PNG') else ('jpg', 'image/jpeg')
            with client.stream('POST', ADOBE_ENDPOINT, params=params, timeout=timeout,
                               data={'search_parameters[similar_image]': '1'},
                               files={'similar_image': (f'image.{suffix}', image_data, mime)}) as response:
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes(32_768):
                    if len(body) + len(chunk) > 500_000 or monotonic() >= deadline:
                        raise ValueError('Ответ Adobe Stock превышает бюджет запроса')
                    body.extend(chunk)
                payload = json.loads(body)
        else:
            endpoint = ADOBE_LOOKUP if image_id else ADOBE_ENDPOINT
            if image_id:
                params.pop('search_parameters[limit]')
                params['ids'] = image_id
            else:
                params['search_parameters[words]'] = term
            payload = json.loads(_read(client, endpoint, params, deadline, 500_000))
    rows = payload.get('files') if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError('Неожиданный ответ Adobe Stock')
    found = []
    for row in rows[:5]:
        if not isinstance(row, dict) or not isinstance(row.get('id'), int) or row['id'] < 1:
            continue
        identifier = str(row['id'])
        if image_id and identifier != image_id:
            continue
        card = public_url(row.get('details_url')) or f'https://stock.adobe.com/images/{identifier}'
        media = public_url(row.get('thumbnail_1000_url') or row.get('thumbnail_url'))
        if not media or card_identity(card) != ('adobe', identifier) or media_identity(media) != ('adobe', identifier):
            continue
        editorial = row.get('is_editorial') is True or str(row.get('content_type', '')).casefold() == 'editorial'
        declarations = [('Adobe Stock API', {'editorialUseOnly': True})] if editorial else []
        evidence = catalog_conditions(card, media, b'', declarations)
        if not evidence.get('license'):
            continue
        found.append(_record(card, media, evidence, _plain(row.get('title'), 160) or f'Adobe Stock {identifier}',
                             _plain(row.get('creator_name'), 140), identifier, 'Adobe Stock API'))
    return found
