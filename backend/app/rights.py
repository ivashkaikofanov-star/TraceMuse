"""Find and verify material-specific licensing for each unique image."""

import base64
import json
import sqlite3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from io import BytesIO
from threading import Lock
import re
from time import monotonic, time
from urllib.parse import urlsplit

import httpx
from PIL import Image

from . import web_images
from .db import connect
from .deepseek import plan_image_searches
from .evidence import HTTP_HEADERS, _catalog_meta, _file_url, _http_url, _license, _pages, _plain, _query, _read
from .license_evidence import _exiftool_executable, _image_metadata, field_url
from .public_web import FetchError
from .photo_license import CONFIRMED_MATCHES, commercial_conditions, photo_credit
from .reverse_search import NAMES, license_links, search_previews, source_key, source_url

NETWORK_ERRORS = (httpx.HTTPError, OSError, ValueError, TypeError, AttributeError, Image.DecompressionBombError)
STOP_WORDS = set('image photo picture logo photograph illustration background slide png jpg jpeg svg webp img file picture vector and with from this version crop copy of the in a by on is for corbis stock фотография слайд фото изображение логотип презентация картинка рисунок скачать версия'.split())
FORMAT_TYPES = {'image/jpeg', 'image/png', 'image/webp'}
CANDIDATES_PER_ENGINE = 24
CANDIDATE_BATCH = 6
CACHE_VERIFIER = 1
EVIDENCE_MAX_AGE = 7 * 24 * 60 * 60


def _cached_evidence(sha):
    try:
        with connect() as db:
            row = db.execute('SELECT checked_at, materials FROM image_evidence WHERE sha256=? AND verifier=? AND checked_at>=?',
                             (sha, CACHE_VERIFIER, int(time()) - EVIDENCE_MAX_AGE)).fetchone()
        if row:
            return row['checked_at'], json.loads(row['materials'])
    except (sqlite3.Error, ValueError):
        pass
    return None


def _remember_evidence(sha, materials):
    verified = [item for item in materials if item['match_kind'] in CONFIRMED_MATCHES and item['license'].get('kind')]
    if not verified:
        return
    now = int(time())
    try:
        with connect() as db:
            db.execute('DELETE FROM image_evidence WHERE checked_at < ?', (now - EVIDENCE_MAX_AGE,))
            db.execute('INSERT INTO image_evidence VALUES (?,?,?,?) ON CONFLICT(sha256) DO UPDATE SET '
                       'verifier=excluded.verifier, checked_at=excluded.checked_at, materials=excluded.materials',
                       (sha, CACHE_VERIFIER, now, json.dumps(verified, ensure_ascii=False)))
    except sqlite3.Error:
        pass


class AuditWeb:
    """Reuse a bounded set of successful page and media reads in one audit."""

    def __init__(self):
        self.entries = {}
        self.order = deque()
        self.size = 0
        self.blocked = {}
        self.lock = Lock()

    def __call__(self, url, deadline, limit):
        host = urlsplit(url).hostname
        with self.lock:
            if self.blocked.get(host, 0) > monotonic():
                raise FetchError('сайт ограничил частоту запросов (HTTP 429)')
            if (cached := self.entries.get(url)) and len(cached.data) <= limit:
                return cached
        try:
            reply = web_images.fetch(url, deadline, limit)
        except FetchError as exc:
            if exc.retry_after:
                with self.lock:
                    self.blocked[host] = monotonic() + exc.retry_after
            raise
        with self.lock:
            if url not in self.entries:
                while self.order and self.size + len(reply.data) > 24 * 1024 * 1024:
                    self.size -= len(self.entries.pop(self.order.popleft()).data)
                self.entries[url] = reply
                self.order.append(url)
                self.size += len(reply.data)
        return reply


def _terms(text: str) -> set[str]:
    return {term for term in re.findall(r'[^\W\d_]{3,}', text.casefold()) if term not in STOP_WORDS}


def _meaningful(text: str) -> str:
    text = re.sub(r'https?://\S+', ' ', text).replace('_', ' ')
    text = re.sub(r'\(\d+\)|\b\d{5,}\b', ' ', text)
    return ' '.join(text.split())[:100] if _terms(text) else ''


def _assets(extraction: dict) -> list[dict]:
    assets = {}
    for image in extraction.get('images', []):
        if not image.get('sha256'):
            continue
        asset = assets.get(image['sha256'])
        if asset is None:
            metadata = image.get('metadata') or (extraction.get('metadata', {})
                                                if extraction.get('format') in {'JPEG', 'PNG', 'WEBP'} else {})
            asset = {**image, 'id': f'I{len(assets) + 1}', 'locations': [], 'search_context': '', 'description': '',
                     'metadata_hint': ' '.join(str(metadata[key]) for key in ('title', 'description') if metadata.get(key)),
                     'prefer_context': extraction.get('format') == 'PDF' or image.get('hash_origin') == 'pdf_export'}
            assets[image['sha256']] = asset
        for placement in image.get('placements') or [image]:
            location = placement.get('location') or 'Загруженное изображение'
            if placement.get('element'):
                location = f"{location} · изображение {placement['element']}"
            if placement.get('region'):
                location = f"{location} · {placement['region']}"
            if location not in asset['locations']:
                asset['locations'].append(location)
            asset['search_context'] = asset['search_context'] or placement.get('context', '')
            asset['description'] = asset['description'] or placement.get('description', '')

    return list(assets.values())


def _material(title: str, info: dict) -> dict:
    license = _license(info)
    artist = _plain(_catalog_meta(info, 'Attribution') or _catalog_meta(info, 'Artist'), 250)
    if artist.casefold().strip('. ') in {'unknown', 'own work', 'n/a', 'неизвестен', 'неизвестно', 'anonymous', 'see below', 'see author'}:
        artist = ''
    record = {
        'title': title.removeprefix('File:'), 'url': _file_url(title), 'author': artist,
        'license': license, 'license_source': 'Wikimedia Commons',
        'description': _plain(_catalog_meta(info, 'ImageDescription'), 240),
    }
    if _http_url(info.get('url'), host='upload.wikimedia.org'):
        record['media_url'] = info['url']
    return record


def _catalog_pages(client, deadline, term):
    return _pages(_query(client, deadline, {
        'generator': 'search', 'gsrsearch': term, 'gsrnamespace': 6, 'gsrlimit': 8,
        'prop': 'imageinfo', 'iiprop': 'sha1|extmetadata|url|mime|size', 'iiurlwidth': 220,
    }))


def _page_image(page: dict) -> dict:
    entries = page.get('imageinfo')
    return entries[0] if isinstance(entries, list) and entries and isinstance(entries[0], dict) else {}



def _record_match(matches, material):
    if source_key(material['url']) not in {source_key(item['url']) for item in matches}:
        matches.append(material)


def _confirmed(matches):
    return commercial_conditions(matches, branded=False, modified=False)['category'] != 'unknown'


def _commons_hash(client, deadline, asset, matches):
    sha1 = asset.get('sha1', '')
    if not re.fullmatch(r'[0-9a-f]{40}', sha1):
        return
    answer = _query(client, deadline, {'list': 'allimages', 'aisha1': sha1, 'ailimit': 5,
                                      'aiprop': 'sha1|canonicaltitle|extmetadata|url'})
    for info in answer.get('allimages', []):
        title = info.get('canonicaltitle', '')
        if info.get('sha1') == sha1 and title.startswith('File:'):
            _record_match(matches, _material(title, info) | {
                'match': 'Совпадение SHA-1 извлечённого изображения', 'match_kind': 'bytes',
            })


def _check_pages(asset, previews, urls, state, read, hints=None, *, deadline=None):
    checks, findings = web_images.compare_links([asset], urls, previews, image_hints=hints, read=read, deadline=deadline)
    state['pages'].extend(checks['pages'])
    found = findings.get(asset['sha256'], {})
    for material in found.get('materials', []):
        _record_match(state['materials'], material)
    state['labels'].extend(found.get('labels', []))
    for link in found.get('links', []):
        state['web_matches'][link['url']] = link
    for page in checks['pages']:
        state['web_matches'].setdefault(page['url'], {
            'url': page['url'], 'verification': 'unavailable' if page['status'] == 'unavailable' else 'unverified',
            'reason': page['reason'],
        })
    return checks


def _metadata(asset, originals, executable, deadline, state, previews, read):
    data = originals.get(asset['sha256'])
    if not executable or not data:
        state['metadata'] = {'status': 'unavailable' if not executable else 'no_original'}
        return
    metadata = _image_metadata(data, '/' + asset['name'], deadline, executable)
    state['metadata'] = {'status': 'checked', 'fields': metadata}
    for field in ('Title', 'Description', 'Creator', 'Artist', 'By-line', 'Credit'):
        if value := metadata.get(field):
            state['labels'].append(_plain(value if isinstance(value, str) else ' '.join(map(str, value[:4]))
                                          if isinstance(value, list) else '', 120))
    addresses = list(dict.fromkeys(
        address for field in ('Source', 'WebStatement', 'License')
        if (address := source_url(field_url(metadata.get(field))))
        and urlsplit(address).hostname != 'creativecommons.org'
    ))
    if addresses:
        _check_pages(asset, previews, addresses, state, read)


def _reverse(asset, search_image, previews, state, read, engine):
    started = monotonic()
    sha = asset['sha256']
    result = search_previews({sha: search_image}, provider=engine)[sha]
    links = license_links(result.matches)
    state['attempts'].extend(attempt | {'seconds': round(monotonic() - started, 2)} for attempt in result.attempts)
    state['engines'].append(result.status)
    if result.status == 'unavailable':
        state['gaps'].append(engine + '_unavailable')
    state['candidates'].extend({'provider': NAMES[engine], 'url': link['url'], 'title': link['title']}
                               for link in links)
    checked = {source_key(page['url']) for page in state['pages'] if page['status'] in {'checked', 'matched'}}
    links = [link for link in links if source_key(link['url']) not in checked]
    if len(links) > CANDIDATES_PER_ENGINE:
        state['gaps'].append(engine + '_candidate_limit')
    stage_end = monotonic() + 48
    for index in range(0, min(len(links), CANDIDATES_PER_ENGINE), CANDIDATE_BATCH):
        if monotonic() >= stage_end:
            state['gaps'].append(engine + '_candidate_budget')
            break
        batch = links[index:index + CANDIDATE_BATCH]
        _check_pages(asset, previews, [link['url'] for link in batch], state, read,
                     {link['url']: [link['thumbnail']] for link in batch if link.get('thumbnail')},
                     deadline=stage_end)
        if _confirmed(state['materials']):
            break
    state['labels'].extend(link['title'] for link in links[:8] if link.get('title'))


def _text_search(client, deadline, asset, previews, term, state):
    sha1 = asset.get('sha1')
    for page in _catalog_pages(client, deadline, term):
        info = _page_image(page)
        if not page['title'].startswith('File:') or info.get('mime') not in FORMAT_TYPES:
            continue
        if sha1 and sha1 == info.get('sha1'):
            match = (0, 'bytes', 'Совпадение SHA-1 извлечённого изображения')
        else:
            url = info.get('url')
            if not _http_url(url, host='upload.wikimedia.org'):
                continue
            try:
                data = _read(client, url, None, deadline, web_images.MAX_DOWNLOAD)
                sample = web_images._image(previews[asset['sha256']])['sample'] if asset['sha256'] in previews else None
                match = web_images._match(asset, web_images._image(data), sample)
            except NETWORK_ERRORS:
                state['gaps'].append('commons_media_unavailable')
                continue
            if not match or match[1] not in CONFIRMED_MATCHES:
                continue
        _record_match(state['materials'], _material(page['title'], info) | {'match': match[2], 'match_kind': match[1]})


def _outcome(asset, state, intended_use, preview, status):
    matches = state['materials']
    decision = commercial_conditions(
        matches, branded=bool(asset.get('logo_references')),
        modified=intended_use in {'redistribute_modified', 'commercial_modified'},
    )
    source = next((item for item in matches if item['match_kind'] in CONFIRMED_MATCHES
                   and item['license'].get('kind') and item['license']['kind'] == decision['category']), None)
    attempts = [attempt | {'provider': NAMES[attempt['provider']]} for attempt in state['attempts']]
    item = {
        'id': asset['id'], 'name': asset['name'], 'locations': asset['locations'], 'rights': decision,
        'status': {'keep': 'reuse', 'credit': 'credit'}.get(decision['action'], 'review'),
        'source': source, 'search_status': status, 'failed': status == 'failed', 'reason': decision['detail'],
        'web_matches': list(state['web_matches'].values()), 'reverse_attempts': attempts,
        'diagnostics': {key: state[key] for key in (
            'pages', 'candidates', 'metadata', 'commons', 'text', 'queries', 'gaps', 'cache', 'seconds', 'resolution',
        )} | {key: asset.get(key) for key in ('sha256', 'sha1', 'phash', 'width', 'height')},
    }
    choice = {'keep': 'Можно использовать', 'credit': 'Нужна подпись', 'restricted': 'Заменить',
              'conditional': 'Нужно выполнить условия', 'unverified': 'Не установлено'}
    decision.update(license_source=source['license_source'] if source else 'Не найден',
                    license_type=source['license']['name'] if source else 'Не установлено',
                    next_action=choice[decision['action']])
    if source:
        item.update(source_url=source['url'], license_url=source['license'].get('url'), media_url=source.get('media_url'))
    if decision['action'] == 'credit' and source:
        item['credit'] = photo_credit(source, intended_use.endswith('modified'))
    if preview:
        item['original_preview'] = base64.b64encode(preview).decode('ascii')
    return item


def _state():
    return {'materials': [], 'labels': [], 'pages': [], 'web_matches': {}, 'candidates': [],
            'attempts': [], 'engines': [], 'metadata': {'status': 'not_started'},
            'commons': 'not_started', 'text': 'not_started', 'queries': [], 'gaps': [],
            'cache': 'not_used', 'seconds': 0, 'resolution': 'not_started'}


def _search_variant(asset, originals, previews):
    sha = asset['sha256']
    data = originals.get(sha)
    if not data:
        return previews.get(sha)
    if len(data) <= 4_000_000 and asset.get('format') in {'JPEG', 'PNG', 'WEBP'}:
        return data
    try:
        from .extraction import jpeg_preview

        with Image.open(BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as image:
            return jpeg_preview(image, 1280)
    except NETWORK_ERRORS:
        return previews.get(sha)


def _search_terms(client, asset, photos, state, terms, budget, limit):
    deadline = monotonic() + budget
    distinct = {}
    for value in terms:
        if isinstance(value, str) and (term := _meaningful(value)):
            distinct.setdefault(term.casefold(), term)
        if len(distinct) == limit:
            break
    for term in distinct.values():
        if monotonic() >= deadline:
            state['text'] = 'budget_exhausted'
            state['gaps'].append('text_budget_exhausted')
            break
        try:
            _text_search(client, min(deadline, monotonic() + 8), asset, photos, term, state)
            state['text'] = 'checked'
            state['queries'].append({'query': term, 'status': 'checked'})
        except NETWORK_ERRORS as exc:
            state['text'] = 'unavailable'
            state['queries'].append({'query': term, 'status': type(exc).__name__})
            state['gaps'].append('text_query_unavailable')
        if _confirmed(state['materials']):
            break


def review_images(extraction: dict, intended_use: str, online: bool, ai_enabled: bool,
                  previews: dict[str, bytes] | None = None, *, report_previews: dict[str, bytes] | None = None,
                  reference: tuple[str, list[str]] | None = None, original_images=None, use_cache=True) -> dict:
    assets = _assets(extraction)
    if not assets:
        return {'status': 'no_images', 'total': 0, 'checked': 0, 'items': []}
    photos = report_previews or previews or {}
    states = {asset['sha256']: _state() for asset in assets}
    if not online:
        return {'status': 'local_only', 'total': len(assets), 'checked': 0, 'items': [
            _outcome(asset, _state(), intended_use, photos.get(asset['sha256']), 'disabled') for asset in assets
        ]}

    read = AuditWeb()
    urls = [*extraction.get('links', []), *(reference[1] if reference else [])]
    linked, findings = web_images.compare_links(assets, urls, photos, read=read)
    if reference:
        linked['reference'] = reference[0]
    for sha, state in states.items():
        state['pages'].extend(linked['pages'])
        if linked.get('omitted'):
            state['gaps'].append('linked_source_limit')
        found = findings.get(sha, {})
        for material in found.get('materials', []):
            _record_match(state['materials'], material)
        state['web_matches'].update((link['url'], link) for link in found.get('links', []))
        state['labels'].extend(found.get('labels', []))
        if _confirmed(state['materials']):
            state['resolution'] = 'provided_source'

    executable = _exiftool_executable()
    originals = original_images.data if original_images is not None else {}
    with httpx.Client(headers=HTTP_HEADERS, follow_redirects=False) as client, ThreadPoolExecutor(max_workers=3) as pool:
        def deterministic(asset):
            sha = asset['sha256']
            state = states[sha]
            started = monotonic()
            try:
                if _confirmed(state['materials']):
                    return
                # Explicit links are an independent, current check. In particular
                # do not replace contradictory fresh evidence with cached evidence.
                if use_cache and (cached := _cached_evidence(sha)) and not state['materials']:
                    checked_at, materials = cached
                    if _confirmed(materials):
                        state['materials'].extend(materials)
                        state['cache'] = {'status': 'hit', 'checked_at': checked_at, 'verifier': CACHE_VERIFIER}
                        state['resolution'] = 'cache'
                        return
                state['cache'] = 'miss' if use_cache else 'bypassed'
                _metadata(asset, originals, executable, monotonic() + 7, state, photos, read)
                if _confirmed(state['materials']):
                    state['resolution'] = 'metadata'
                    return
                try:
                    _commons_hash(client, monotonic() + 9, asset, state['materials'])
                    state['commons'] = 'checked'
                except NETWORK_ERRORS as exc:
                    state['commons'] = f'error: {type(exc).__name__}'
                    state['gaps'].append('commons_unavailable')
                if _confirmed(state['materials']):
                    state['resolution'] = 'commons'
                    return
                if previews is not None:
                    variant = _search_variant(asset, originals, previews)
                    if variant:
                        for engine in ('yandex', 'lens'):
                            _reverse(asset, variant, photos, state, read, engine)
                            if _confirmed(state['materials']):
                                state['resolution'] = engine
                                return
                    else:
                        state['gaps'].append('reverse_image_unavailable')
                terms = (asset['description'], asset['metadata_hint'], *state['labels'],
                         asset['search_context'], asset['name'].rsplit('.', 1)[0])
                _search_terms(client, asset, photos, state, terms, 22, 4)
                if _confirmed(state['materials']):
                    state['resolution'] = 'text'
            finally:
                state['seconds'] = round(monotonic() - started, 2)

        list(pool.map(deterministic, assets))
        remaining = [asset for asset in assets if not _confirmed(states[asset['sha256']]['materials'])]
        planning = {'status': 'disabled', 'queries': {}}
        if ai_enabled and remaining:
            try:
                planning = plan_image_searches([
                    {'id': asset['id'], 'name': asset['name'], 'context': asset['search_context'][:360],
                     'description': asset['description'] or asset['metadata_hint'],
                     'visual_hint': next(iter(states[asset['sha256']]['labels']), '')}
                    for asset in remaining[:12]
                ], intended_use)
            except NETWORK_ERRORS:
                planning = {'status': 'unavailable', 'queries': {}}

            def supplemental(asset):
                state = states[asset['sha256']]
                query = planning['queries'].get(asset['id'], {}).get('source')
                if query and all(_meaningful(query).casefold() != row['query'].casefold() for row in state['queries']):
                    started = monotonic()
                    _search_terms(client, asset, photos, state, (query,), 8, 1)
                    state['seconds'] += round(monotonic() - started, 2)
                    if _confirmed(state['materials']):
                        state['resolution'] = 'ai_query'

            list(pool.map(supplemental, remaining))

    items = []
    for asset in assets:
        sha = asset['sha256']
        state = states[sha]
        if any(page['status'] in {'unavailable', 'incomplete'} for page in state['pages']):
            state['gaps'].append('page_or_primary_media_incomplete')
        if any(link.get('terms_failed') for link in state['web_matches'].values()):
            state['gaps'].append('licence_terms_incomplete')
        if _confirmed(state['materials']):
            status = 'completed'
            if state['resolution'] != 'cache':
                _remember_evidence(sha, state['materials'])
        elif state['gaps']:
            status = 'partial' if state['commons'] == 'checked' or 'found' in state['engines'] else 'failed'
            if state['engines'] and all(result == 'unavailable' for result in state['engines']):
                status = 'failed'
        elif state['commons'] == 'checked' or state['pages']:
            status = 'completed'
        else:
            status = 'failed'
        if status != 'completed' or not _confirmed(state['materials']):
            exact = [item for item in state['materials']
                     if item['match_kind'] in CONFIRMED_MATCHES and item['license'].get('kind')]
            if len(exact) > 1:
                try:
                    with connect() as db:
                        db.execute('DELETE FROM image_evidence WHERE sha256=?', (sha,))
                except sqlite3.Error:
                    pass
        items.append(_outcome(asset, state, intended_use, photos.get(sha), status))

    return {'status': 'partial' if any(item['search_status'] != 'completed' for item in items) else 'complete',
            'total': len(assets), 'checked': len(assets), 'model_status': planning['status'],
            'linked_check': linked, 'items': items, 'checked_at': datetime.now(UTC).isoformat(timespec='seconds')}
