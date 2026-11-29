"""Find and verify material-specific licensing for each unique image."""

import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Lock
import re
from time import monotonic
from urllib.parse import urlsplit

import httpx
from PIL import Image

from . import web_images
from .deepseek import plan_image_searches
from .evidence import HTTP_HEADERS, _catalog_meta, _file_url, _http_url, _license, _pages, _plain, _query, _read
from .license_evidence import _exiftool_executable, _image_metadata, field_url
from .public_web import FetchError
from .photo_license import CONFIRMED_MATCHES, commercial_conditions, photo_credit
from .reverse_search import NAMES, license_links, search_previews, source_key, source_url

NETWORK_ERRORS = (httpx.HTTPError, OSError, ValueError, TypeError, AttributeError, Image.DecompressionBombError)
STOP_WORDS = set('image photo picture logo photograph illustration background slide png jpg jpeg svg webp img file picture vector and with from this version crop copy of the in a by on is for corbis stock фотография слайд фото изображение логотип презентация картинка рисунок скачать версия'.split())
FORMAT_TYPES = {'image/jpeg', 'image/png', 'image/webp'}
CANDIDATES_PER_ENGINE = 12
CANDIDATE_BATCH = 4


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


def _check_pages(asset, previews, urls, state, read, hints=None):
    checks, findings = web_images.compare_links([asset], urls, previews, image_hints=hints, read=read)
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
    if title := metadata.get('Title'):
        state['labels'].append(_plain(title, 120))
    addresses = list(dict.fromkeys(
        address for field in ('Source', 'WebStatement', 'License')
        if (address := source_url(field_url(metadata.get(field))))
        and urlsplit(address).hostname != 'creativecommons.org'
    ))
    if addresses:
        _check_pages(asset, previews, addresses, state, read)


def _reverse(asset, previews, state, read, engine):
    sha = asset['sha256']
    result = search_previews({sha: previews[sha]}, provider=engine)[sha]
    links = license_links(result.matches)
    state['attempts'].extend(result.attempts)
    state['engines'].append(result.status)
    state['candidates'].extend({'provider': NAMES[engine], 'url': link['url'], 'title': link['title']}
                               for link in links)
    checked = {source_key(page['url']) for page in state['pages'] if page['status'] != 'unavailable'}
    links = [link for link in links if source_key(link['url']) not in checked][:CANDIDATES_PER_ENGINE]
    for index in range(0, len(links), CANDIDATE_BATCH):
        batch = links[index:index + CANDIDATE_BATCH]
        _check_pages(asset, previews, [link['url'] for link in batch], state, read,
                     {link['url']: [link['thumbnail']] for link in batch if link.get('thumbnail')})
        if _confirmed(state['materials']):
            break
    if links and not state['labels']:
        if label := next((_meaningful(link['title']) for link in links if _meaningful(link['title'])), ''):
            state['labels'].append(label)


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
        'diagnostics': {key: state[key] for key in ('pages', 'candidates', 'metadata', 'commons', 'text')},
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
            'commons': 'not_started', 'text': 'not_started'}


def review_images(extraction: dict, intended_use: str, online: bool, ai_enabled: bool,
                  previews: dict[str, bytes] | None = None, *, report_previews: dict[str, bytes] | None = None,
                  reference: tuple[str, list[str]] | None = None, original_images=None) -> dict:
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
        found = findings.get(sha, {})
        state['materials'].extend(found.get('materials', []))
        state['web_matches'].update((link['url'], link) for link in found.get('links', []))
        state['labels'].extend(found.get('labels', []))

    executable = _exiftool_executable()
    originals = original_images.data if original_images is not None else {}
    deadline = monotonic() + 125
    with httpx.Client(headers=HTTP_HEADERS, follow_redirects=False) as client, ThreadPoolExecutor(max_workers=3) as pool:
        def search_original(asset):
            sha = asset['sha256']
            state = states[sha]
            if _confirmed(state['materials']) or monotonic() >= deadline:
                return
            _metadata(asset, originals, executable, monotonic() + 5, state, photos, read)
            if _confirmed(state['materials']):
                return
            try:
                _commons_hash(client, monotonic() + 7, asset, state['materials'])
                state['commons'] = 'checked'
            except NETWORK_ERRORS as exc:
                state['commons'] = f'error: {type(exc).__name__}'
            if not _confirmed(state['materials']) and previews is not None and sha in previews:
                for engine in ('yandex', 'lens'):
                    if monotonic() >= deadline:
                        state['engines'].append('unavailable')
                        state['attempts'].append({'provider': engine, 'status': 'budget_exhausted'})
                        break
                    _reverse(asset, previews, state, read, engine)
                    if _confirmed(state['materials']):
                        break

        list(pool.map(search_original, assets))
        remaining = [asset for asset in assets if not _confirmed(states[asset['sha256']]['materials'])]
        planning = plan_image_searches([
            {'id': asset['id'], 'name': asset['name'], 'context': asset['search_context'][:360],
             'description': asset['description'] or asset['metadata_hint'],
             'visual_hint': next(iter(states[asset['sha256']]['labels']), '')}
            for asset in remaining[:12]
        ], intended_use) if ai_enabled and remaining else {'status': 'disabled', 'queries': {}}

        def search_text(asset):
            state = states[asset['sha256']]
            if monotonic() >= deadline:
                state['text'] = 'budget_exhausted'
                return
            query = planning['queries'].get(asset['id'], {}).get('source')
            for hint in (query, asset['description'], asset['metadata_hint'], *state['labels'],
                         asset['search_context'], asset['name'].rsplit('.', 1)[0]):
                if hint and (term := _meaningful(hint)):
                    try:
                        _text_search(client, monotonic() + 8, asset, photos, term, state)
                        state['text'] = 'checked'
                    except NETWORK_ERRORS:
                        state['text'] = 'unavailable'
                    break

        list(pool.map(search_text, remaining))

    items = []
    for asset in assets:
        sha = asset['sha256']
        state = states[sha]
        engines = state['engines']
        if _confirmed(state['materials']):
            status = 'completed'
        elif engines and all(result == 'unavailable' for result in engines):
            status = 'failed'
        elif 'found' in engines or engines and all(result == 'no_results' for result in engines):
            attempted_pages = [page for page in state['pages'] if page['status'] != 'unavailable']
            essential_blocked = ('unavailable' in engines and not attempted_pages
                                 and state['text'] != 'checked')
            status = 'failed' if essential_blocked else 'partial' if 'unavailable' in engines else 'completed'
        elif previews is None and (state['commons'] == 'checked' or any(
            page['status'] != 'unavailable' for page in state['pages']
        )):
            status = 'completed'
        else:
            status = 'failed'
        items.append(_outcome(asset, state, intended_use, photos.get(sha), status))

    return {'status': 'partial' if any(item['search_status'] != 'completed' for item in items) else 'complete',
            'total': len(assets), 'checked': len(assets), 'model_status': planning['status'],
            'linked_check': linked, 'items': items, 'checked_at': datetime.now(UTC).isoformat(timespec='seconds')}
