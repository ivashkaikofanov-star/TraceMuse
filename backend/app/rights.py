"""Find and verify material-specific licensing for each unique image."""

import base64
import json
import sqlite3
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
from io import BytesIO
from threading import Lock
import re
from time import monotonic, sleep, time
from urllib.parse import quote, unquote, urlsplit

import httpx
from PIL import Image

from . import commons, web_images
from .catalog_search import catalog_adapters
from .config import settings
from .db import connect
from .deepseek import plan_image_searches
from .evidence import HTTP_HEADERS, _pages, _plain, _query, _read
from .license_evidence import MetadataReadError, _exiftool_executable, _image_metadata
from .public_web import FetchError, retry_after
from .photo_license import CONFIRMED_MATCHES, commercial_conditions, match_strength, merge_material, merge_web_evidence, photo_credit
from .media_metadata import LABEL_FIELDS, metadata_hints, metadata_values
from .reverse_search import NAMES, LICENSE_SITES, license_links, search_previews, source_key, source_url
from .visual_match import normalized
from .stock_sources import card_from_clue, filename_hint, media_identity
from .stock_api import adobe_stock
from .watermark import clue_hints, recognize_watermark

NETWORK_ERRORS = (httpx.HTTPError, OSError, ValueError, TypeError, AttributeError, Image.DecompressionBombError)
STOP_WORDS = set('image photo picture logo photograph illustration background slide png jpg jpeg svg webp img file picture vector and with from this version crop copy of the in a by on is for corbis stock фотография слайд фото изображение логотип презентация картинка рисунок скачать версия'.split())
FORMAT_TYPES = {'image/jpeg', 'image/png', 'image/webp'}
CANDIDATE_BATCH = 6
CACHE_VERIFIER = 3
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

    def __init__(self, *, use_cache=True):
        self.entries = {}
        self.use_cache = use_cache
        self.order = deque()
        self.size = 0
        self.blocked = {}
        self.failures = {}
        self.pending = {}
        self.catalog_paused = {}
        self.metadata_cache = {}
        self.lock = Lock()

    def media_metadata(self, data, url, deadline, executable):
        from hashlib import sha256

        digest = sha256(data).hexdigest()
        with self.lock:
            cached = self.metadata_cache.get(digest)
        if cached is not None:
            return cached
        result = _image_metadata(data, url, min(deadline, monotonic() + 3), executable)
        with self.lock:
            if len(self.metadata_cache) < 256:
                self.metadata_cache.setdefault(digest, result)
        return result

    def __call__(self, url, deadline, limit):
        host = urlsplit(url).hostname
        key = url, limit
        with self.lock:
            if (cached := self.entries.get(url)) and len(cached.data) <= limit:
                return cached
            blocked = self.blocked.get(host)
            if blocked and blocked[0] > monotonic():
                raise FetchError(blocked[1], transport={'host': host, 'category': 'cooldown', 'retry_at': blocked[0]})
            pending = self.pending.get(key)
            if pending is None:
                self.pending[key] = future = Future()
        if pending is not None:
            try:
                return pending.result(timeout=max(0, deadline - monotonic()))
            except TimeoutError as exc:
                raise FetchError('истекло время ожидания общего запроса', transport={'category': 'timeout'}) from exc
        try:
            reply = self._request(url, deadline, limit)
            with self.lock:
                self.failures.pop(host, None)
                if url not in self.entries:
                    while self.order and self.size + len(reply.data) > 24 * 1024 * 1024:
                        self.size -= len(self.entries.pop(self.order.popleft()).data)
                    self.entries[url] = reply
                    self.order.append(url)
                    self.size += len(reply.data)
            future.set_result(reply)
            return reply
        except BaseException as exc:
            if isinstance(exc, FetchError):
                self._pause_after_error(host, exc)
                with self.lock:
                    if paused := self.blocked.get(host):
                        exc.transport['retry_at'] = paused[0]
            future.set_exception(exc)
            raise
        finally:
            with self.lock:
                self.pending.pop(key, None)

    @staticmethod
    def _transient(error):
        return not error.transport.get('access_challenge') and (
                error.transport.get('category') in {'connect', 'timeout', 'connection_reset'}
                or error.transport.get('http') in {502, 503, 504})

    def _request(self, url, deadline, limit):
        try:
            return web_images.fetch(url, deadline, limit)
        except FetchError as exc:
            if not self._transient(exc) or exc.retry_after or deadline - monotonic() < 1:
                raise
            sleep(0.2)
            return web_images.fetch(url, deadline, limit)

    def _pause_after_error(self, host, exc):
        with self.lock:
            if exc.retry_after or exc.transport.get('http') == 429:
                self.blocked[host] = monotonic() + (exc.retry_after or 45), str(exc)
            elif self._transient(exc):
                self.failures[host] = self.failures.get(host, 0) + 1
                if self.failures[host] == 3:
                    self.blocked[host] = monotonic() + 45, 'проверка сайта приостановлена после сетевых ошибок'
                    self.failures.pop(host)


def _terms(text: str) -> set[str]:
    return {term for term in re.findall(r'[^\W\d_]{3,}', text.casefold()) if term not in STOP_WORDS}


def _meaningful(text: str) -> str:
    text = re.sub(r'https?://\S+', ' ', text).replace('_', ' ')
    text = re.sub(r'(?i)^(?:file|файл):\s*|\s*[-–|]\s*(?:Wikimedia Commons|Wikimedia)$', '', text)
    text = re.sub(r'(?i)\.(?:jpe?g|png|webp|gif|svg)(?=\s|$)', '', text)
    text = re.sub(r'\(\d+\)', ' ', text)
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
            asset = {**image, 'id': f'I{len(assets) + 1}', 'locations': [], 'slides': set(), 'search_context': '', 'description': '',
                     'metadata_hint': ' '.join(str(metadata[key]) for key in ('title', 'description') if metadata.get(key)),
                     'prefer_context': extraction.get('format') == 'PDF' or image.get('hash_origin') == 'pdf_export'}
            assets[image['sha256']] = asset
        for placement in image.get('placements') or [image]:
            location = placement.get('location') or 'Загруженное изображение'
            if extraction.get('format') == 'PPTX' and (slide := re.fullmatch(r'Слайд (\d+)', location)):
                asset['slides'].add(int(slide[1]))
            if placement.get('element'):
                location = f"{location} · изображение {placement['element']}"
            if placement.get('region'):
                location = f"{location} · {placement['region']}"
            if location not in asset['locations']:
                asset['locations'].append(location)
            asset['search_context'] = asset['search_context'] or placement.get('context', '')
            asset['description'] = asset['description'] or placement.get('description', '')

    return list(assets.values())


def _catalog_pages(client, deadline, term):
    return _pages(_query(client, deadline, {
        'generator': 'search', 'gsrsearch': term, 'gsrnamespace': 6, 'gsrlimit': 8,
        'prop': 'imageinfo', 'iiprop': commons.IMAGE_INFO, 'iiurlwidth': 960,
    }))


def _record_match(matches, material):
    key = source_key(material['url'])
    for index, item in enumerate(matches):
        if key == source_key(item['url']):
            matches[index] = merge_material(item, material)
            return
    matches.append(material)


def _confirmed(matches):
    return commercial_conditions(matches, branded=False, modified=False)['category'] not in {'unknown', 'public_domain_mark'}


def _commons_hash(client, deadline, asset, matches):
    found, detail = commons.exact(client, deadline, asset.get('sha1'), query=_query)
    for entry in found:
        _record_match(matches, entry)
    if detail['licenses']:
        if _confirmed(found):
            detail['status'] = 'licence_confirmed'
        else:
            detail['status'] = 'licence_rejected'
            detail['rejected'].append('conflicting_licences_or_attributes')
    return detail


def _check_pages(asset, previews, urls, state, read, hints=None, *, deadline=None, target_only=False):
    checks, findings = web_images.compare_links([asset], urls, previews, image_hints=hints, read=read,
                                               deadline=deadline, target_only=target_only)
    state['pages'].extend(checks['pages'])
    found = findings.get(asset['sha256'], {})
    for material in found.get('materials', []):
        _record_match(state['materials'], material)
    state['labels'].extend(found.get('labels', []))
    for link in found.get('links', []):
        url = link['url']
        state['web_matches'][url] = merge_web_evidence(state['web_matches'].get(url), link)
        if not target_only:
            _enqueue_matched_leads(state, link)
    for page in checks['pages']:
        state['web_matches'].setdefault(page['url'], {
            'url': page['url'], 'verification': 'unavailable' if page['status'] == 'unavailable' else 'unverified',
            'reason': page['reason'],
        })
    return checks


def _metadata(asset, originals, executable, state, previews, read):
    if asset['sha256'] not in originals:
        state['metadata'] = {'status': 'no_original'}
        return
    if not executable:
        state['metadata'] = {'status': 'unavailable'}
        return
    try:
        metadata = _image_metadata(originals.get(asset['sha256']), '/' + asset['name'],
                                   monotonic() + 3, executable, strict=True)
    except MetadataReadError as exc:
        state['metadata'] = {'status': 'error', 'reason': str(exc)}
        return
    hints = metadata_hints(metadata)
    state['metadata'] = {'status': 'checked' if metadata else 'no_metadata', 'fields': metadata, 'hints': hints}
    for field in LABEL_FIELDS:
        state['labels'].extend(value[:240] for value in list(metadata_values(metadata.get(field)))[:4])
    addresses = list(dict.fromkeys(address for raw in hints['source_leads'] if (address := source_url(raw))))
    if addresses:
        for address in addresses:
            _enqueue_source(state, address, 'card', 0, 'metadata', 'uploaded_metadata')
        _drain_sources(asset, previews, state, read, monotonic() + settings.metadata_card_timeout_seconds)


def _ai_metadata(state):
    hints = [(state.get('metadata') or {}).get('hints', {}),
             *(link.get('metadata_hints', {}) for link in state['web_matches'].values()
               if link.get('match_kind') in CONFIRMED_MATCHES)]
    return [{key: hint[key] for key in ('author_hint', 'provider_hint', 'asset_id_hint') if hint.get(key)}
            for hint in hints[:8]]


def _watermark(asset, data, previews, state, read, *, extended=False):
    result = recognize_watermark(data, extended=True) if extended else recognize_watermark(data)
    hints = result.get('hints', [])
    if extended:
        state['ocr']['extended'] = result
    else:
        state['ocr'] = result
    state['watermark'] = list(dict.fromkeys([*state['watermark'], *(hint['value'] for hint in hints)]))
    addresses = [url for hint in hints if hint['kind'] == 'asset_id'
                 and (url := card_from_clue(hint['provider'], hint['id']))]
    for address in addresses:
        _enqueue_source(state, address, 'card', 0, 'ocr', 'watermark_id')
    if addresses:
        _drain_sources(asset, previews, state, read, monotonic() + settings.metadata_card_timeout_seconds)


def _indexed_source(media_url):
    parsed = urlsplit(media_url)
    path = unquote(parsed.path)
    if media_identity(media_url) or web_images._stock_card(media_url):
        # The media URL itself lets the verifier record which file was matched
        # and whether the provider's corresponding card is available.
        return media_url
    if parsed.hostname in {'upload.wikimedia.org', 'thumb.wikimedia.org'}:
        if match := re.match(r'^/wikipedia/commons/(?:thumb/)?[a-f0-9]/[a-f0-9]{2}/([^/]+)', path):
            return 'https://commons.wikimedia.org/wiki/File:' + quote(match[1])
    if parsed.hostname == 'images.pexels.com':
        if match := re.match(r'^/photos/(\d+)/', path):
            return f'https://www.pexels.com/photo/{match[1]}/'
    if parsed.hostname == 'live.staticflickr.com':
        if match := re.fullmatch(r'/\d+/(\d{1,24})_[a-zA-Z\d]+(?:_[a-zA-Z\d]+)?\.[a-z]+', path):
            return 'https://www.flickr.com/photo.gne?id=' + match[1]
    return None


def _enqueue_source(state, url, kind, priority, provider, reason, *, positions=(), media=(), depth=0):
    if not (url := source_url(url)):
        return
    key = source_key(url)
    task = state['queue'].setdefault(key, {'url': url, 'kind': kind, 'priority': priority,
                                          'provider': provider, 'reason': reason, 'positions': [],
                                          'origins': [], 'attempts': 0, 'status': 'pending', 'retry_at': None,
                                          'media': [], 'depth': depth})
    if priority < task['priority']:
        task.update(priority=priority, kind=kind, provider=provider, reason=reason)
    task['depth'] = min(task['depth'], depth)
    if reason not in task['origins']:
        task['origins'].append(reason)
    task['positions'] = sorted(set(task['positions']) | set(positions))
    task['media'] = list(dict.fromkeys([*task['media'], *media]))


def _enqueue_matched_leads(state, link):
    if link.get('match_kind') not in CONFIRMED_MATCHES:
        return
    parent = state['queue'].get(source_key(link.get('checked_url') or link['url']))
    depth = parent['depth'] + 1 if parent else 1
    if depth <= 3:
        for lead in link.get('source_leads', ()):
            _enqueue_source(state, lead, 'card', 0, 'metadata', 'matched_web_copy', depth=depth)


def _drain_sources(asset, previews, state, read, deadline):
    while monotonic() < deadline and not _confirmed(state['materials']):
        now = monotonic()
        batch = sorted((task for task in state['queue'].values()
                        if task['status'] == 'pending'
                        or (task['status'] == 'deferred' and task['retry_at'] <= now)),
                       key=lambda task: (task['priority'], task['positions'][:1]))[:CANDIDATE_BATCH]
        if not batch:
            break
        checks = _check_pages(asset, previews, [task['url'] for task in batch], state, read,
                              {task['url']: task['media'] for task in batch}, deadline=deadline)
        pages = {source_key(page['url']): page for page in checks['pages']}
        attempted = False
        for task in batch:
            page = pages.get(source_key(task['url']))
            if not page or page['status'] == 'pending':
                if not page:
                    task.update(status='unavailable', rejection='source_unavailable')
                continue
            attempted = True
            transport = page.get('transport') or {}
            task['attempts'] += transport.get('category') != 'cooldown'
            retry = transport.get('retry_at')
            transient = transport.get('category') in {'connect', 'timeout', 'connection_reset'} or transport.get('http') in {429, 502, 503, 504}
            if (page['status'] == 'unavailable' and transport.get('http') not in {401, 403}
                    and transport.get('category') != 'captcha' and not transport.get('access_challenge')
                    and (retry or transient) and task['attempts'] < 2):
                task.update(status='deferred', retry_at=retry or monotonic() + 2)
            elif page.get('matched_images'):
                task.update(status='matched', retry_at=None)
            elif page['status'] in {'unavailable', 'incomplete'}:
                task.update(status='unavailable', retry_at=None, rejection='source_unavailable')
            else:
                task.update(status='checked', retry_at=None)
        if not attempted:
            break


def _reverse(asset, search_image, previews, state, read, engine):
    started = monotonic()
    before_pages = len(state['pages'])
    before_urls = set(state['web_matches'])
    sha = asset['sha256']
    result = search_previews({sha: search_image}, provider=engine)[sha]
    links = license_links(result.matches)
    before_queue = set(state['queue'])
    indexed = set()
    for row in result.matches:
        positions = row.get('positions', ())
        for value in (row.get('url'), row.get('original_image'), row.get('thumbnail')):
            if not (url := source_url(value)):
                continue
            if source := _indexed_source(url):
                indexed.add(source_key(source))
                _enqueue_source(state, source, 'media' if source == url else 'card', 1, engine,
                                'indexed_official_media', positions=positions, media=[url])
            if clue := filename_hint(url):
                if card := card_from_clue(clue['provider'], clue['id']):
                    indexed.add(source_key(card))
                    _enqueue_source(state, card, 'card', 2, engine, 'indexed_filename', positions=positions)
            if value != row.get('url') and source_url(url, reverse=True):
                _enqueue_source(state, url, 'media', 12, engine, 'indexed_media', positions=positions)
    for index, link in enumerate(links):
        url = link['url']
        host = urlsplit(url).hostname or ''
        is_card = bool(web_images.card_identity(url) or host == 'commons.wikimedia.org'
                       or source_key(url)[1] in {'wallpaper', 'photo'})
        priority = 1 if is_card else 4 if any(host == site or host.endswith('.' + site) for site in LICENSE_SITES) else 6
        _enqueue_source(state, url, 'card' if is_card else 'page', priority, engine,
                        'indexed_page', positions=link.get('positions', [index + 1]),
                        media=[link[field] for field in ('original_image', 'thumbnail') if link.get(field)])
    added = [task for key, task in state['queue'].items() if key not in before_queue]
    attempt_rows = [attempt | {'seconds': round(monotonic() - started, 2),
                               'returned': attempt.get('details', {}).get('raw_candidates', len(result.matches)),
                               'usable': len(added),
                               'indexed_sources': len(indexed)}
                    for attempt in result.attempts]
    state['attempts'].extend(attempt_rows)
    state['engines'].append(result.status)
    if result.status == 'unavailable':
        state['gaps'].append(engine + '_unavailable')
    state['candidates'].extend({'provider': NAMES[engine], 'url': task['url'], 'title': task['reason']}
                               for task in added)
    if added:
        _drain_sources(asset, previews, state, read, min(state['queue_deadline'], monotonic() + 48))
    state['labels'].extend(link['title'] for link in links[:8] if link.get('title'))
    state['labels'].extend(link['description'] for link in links[:4] if link.get('description'))
    pages = state['pages'][before_pages:]
    matched = [link for url, link in state['web_matches'].items() if url not in before_urls
               and link.get('match_kind') in CONFIRMED_MATCHES]
    for attempt in attempt_rows:
        attempt.update(pages_checked=len(pages), media_checked=sum(page.get('media_checked', 0) for page in pages),
                       verified_matches=len(matched),
                       licence_confirmed=_confirmed(state['materials']))


def _text_search(client, deadline, asset, previews, term, state):
    sha1 = asset.get('sha1')
    for page in _catalog_pages(client, deadline, term):
        info = commons.image_info(page)
        if not page['title'].startswith('File:') or info.get('mime') not in FORMAT_TYPES:
            continue
        if sha1 and sha1 == info.get('sha1'):
            match = (0, 'bytes', 'Совпадение SHA-1 извлечённого изображения')
        else:
            match = None
            sample = web_images.source_visual(asset, previews)
            for url in commons.media_urls(info):
                if monotonic() >= deadline:
                    break
                try:
                    picture = web_images._image(_read(client, url, None, deadline, settings.web_image_max_bytes))
                    match = web_images._match(asset, picture, *sample)
                except NETWORK_ERRORS:
                    state['gaps'].append('commons_media_unavailable')
                    continue
                # The file API binds this thumbnail to the same Commons file
                # and the local verifier still requires a strong image match.
                if match and match[1] in CONFIRMED_MATCHES:
                    break
            if not match or match[1] not in CONFIRMED_MATCHES:
                continue
        _record_match(state['materials'], commons.material(page['title'], info) | {'match': match[2], 'match_kind': match[1]})


def _outcome(asset, state, intended_use, preview, status):
    matches = state['materials']
    decision = commercial_conditions(
        matches, branded=bool(asset.get('logo_references')),
        modified=intended_use in {'redistribute_modified', 'commercial_modified'},
    )
    source = max((item for item in matches if item['match_kind'] in CONFIRMED_MATCHES
                  and item['license'].get('kind') and item['license']['kind'] == decision['category']),
                 key=match_strength, default=None)
    attempts = [attempt | {'provider': NAMES[attempt['provider']]} for attempt in state['attempts']]
    queue = list(state['queue'].values())
    queue_counts = {name: sum(task['status'] == name for task in queue)
                    for name in ('checked', 'matched', 'deferred', 'unavailable', 'pending')}
    matched_media = [link['media_url'] for link in state['web_matches'].values()
                     if link.get('media_url') and link.get('match_kind') in CONFIRMED_MATCHES]
    rejections = list(dict.fromkeys(link['license_rejection'] for link in state['web_matches'].values()
                                    if link.get('license_rejection')))
    if 'candidate_budget' in state['blocking_gaps']:
        rejections.append('budget_exhausted')
    item = {
        'id': asset['id'], 'name': asset['name'], 'locations': asset['locations'], 'rights': decision,
        'status': {'keep': 'reuse', 'credit': 'credit'}.get(decision['action'], 'review'),
        'source': source, 'search_status': status, 'failed': status == 'failed', 'reason': decision['detail'],
        'web_matches': list(state['web_matches'].values()), 'reverse_attempts': attempts,
        'diagnostics': {key: state[key] for key in (
            'pages', 'candidates', 'metadata', 'commons', 'text', 'queries', 'gaps', 'cache', 'seconds', 'resolution',
            'blocking_gaps', 'catalogs', 'watermark', 'ocr', 'commons_detail', 'image_input', 'stage_seconds',
        )} | {key: asset.get(key) for key in ('sha256', 'sha1', 'phash', 'width', 'height', 'format')} | {
            'queue': queue, 'queue_counts': queue_counts,
            'raw_candidates': sum(row.get('returned', 0) for row in state['attempts']),
            'filtered_candidates': len(queue), 'checked_candidates': queue_counts['checked'] + queue_counts['matched'],
            'deferred_candidates': queue_counts['deferred'], 'pending_candidates': queue_counts['pending'],
            'metadata_source_leads': sum(task['provider'] == 'metadata' for task in queue),
            'matched_media': list(dict.fromkeys(matched_media)), 'license_rejections': rejections,
        },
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
            'cache': 'not_used', 'seconds': 0, 'resolution': 'not_started',
            'blocking_gaps': [], 'catalogs': [], 'watermark': [], 'ocr': {'status': 'not_started'},
            'commons_detail': {}, 'image_input': {}, 'stage_seconds': {}, 'queue': {}, 'queue_deadline': float('inf')}


def _search_variant(asset, originals, previews):
    sha = asset['sha256']
    data = originals.get(sha)
    if not data:
        return previews.get(sha), 'report_fallback'
    if len(data) <= 4_000_000 and asset.get('format') in {'JPEG', 'PNG', 'WEBP'}:
        return data, 'original'
    try:
        from .extraction import jpeg_preview

        with Image.open(BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as image:
            return jpeg_preview(normalized(image), 1280, quality=88), 'search_copy'
    except NETWORK_ERRORS:
        return previews.get(sha), 'report_fallback'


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


def _verify_catalog_material(asset, photos, state, material, deadline, read):
    url = material['media_url']
    page = {'url': material['url'], 'status': 'unavailable', 'reason': '', 'media_checked': 0, 'via': 'catalog_api'}
    state['pages'].append(page)
    try:
        media = read(url, deadline, settings.web_image_max_bytes)
        expected, actual = urlsplit(url), urlsplit(media.url)
        if (expected.hostname, expected.path) != (actual.hostname, actual.path) or actual.scheme != 'https':
            raise FetchError('адрес каталожного превью изменился при переадресации')
        picture = web_images._image(media.data)
        match = web_images._match(asset, picture, None)
        if not match:
            match = web_images._match(asset, picture, *web_images.source_visual(asset, photos))
    except NETWORK_ERRORS as exc:
        page['reason'] = web_images._check_error(exc)
        if isinstance(exc, FetchError) and exc.transport:
            page['transport'] = exc.transport
        return False
    page.update(status='checked', media_checked=1)
    if media.transport:
        page['transport'] = media.transport
    if not match:
        return False
    _, kind, description = match
    findings = {'url': material['url'], 'title': material['title'], 'match_kind': kind, 'match': description,
                'verification': 'verified' if kind in CONFIRMED_MATCHES else 'possible'}
    if kind in CONFIRMED_MATCHES:
        findings.update(media_url=media.url, matched_media=[media.url], source_type='catalog_api')
        metadata = web_images.read_media_metadata(media.data, media.url, deadline, read)
        hints = {key: value for key, value in metadata_hints(metadata).items() if value}
        if hints:
            findings.update(metadata_hints=hints, source_leads=hints.get('source_leads', []))
    state['web_matches'][material['url']] = merge_web_evidence(state['web_matches'].get(material['url']), findings)
    _enqueue_matched_leads(state, findings)
    if kind not in CONFIRMED_MATCHES:
        return False
    page['status'] = 'matched'
    _record_match(state['materials'], material | {'match_kind': kind, 'match': description})
    return True


def _verify_catalog_leads(asset, photos, state, leads, row, deadline, read):
    name = row['provider']
    state['candidates'].extend({'provider': name, 'url': lead['url'], 'title': lead['title']} for lead in leads)
    pages = []
    for lead in leads:
        if material := lead.get('official_material'):
            row['verified_matches'] += _verify_catalog_material(asset, photos, state, material, deadline, read)
        else:
            pages.append(lead['url'])
    if pages:
        _check_pages(asset, photos, pages, state, read, deadline=deadline)


def _catalog_error(exc, name, read):
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in {401, 403, 429, 502, 503, 504}:
            delay = retry_after(exc.response.headers.get('Retry-After', '')) or 60
            with read.lock:
                read.catalog_paused[name] = (monotonic() + delay, f'HTTP {status}')
        return f'HTTP {status}'
    return type(exc).__name__


def _search_catalogs(client, asset, photos, state, terms, read):
    deadline = monotonic() + 14
    query = next((term for value in terms if isinstance(value, str) and (term := _meaningful(value))), '')
    if not query:
        return
    for name, search in catalog_adapters().items():
        if monotonic() >= deadline:
            state['catalogs'].append({'provider': name, 'status': 'budget_exhausted', 'searched': False})
            continue
        if name == 'Pixabay API' and not read.use_cache:
            state['catalogs'].append({'provider': name, 'status': 'provider_cache_required', 'searched': False})
            continue
        with read.lock:
            paused = read.catalog_paused.get(name)
        if paused and paused[0] > monotonic():
            state['catalogs'].append({'provider': name, 'status': paused[1], 'searched': False})
            continue
        try:
            leads = search(client, min(deadline, monotonic() + 6), query)
        except NETWORK_ERRORS as exc:
            state['catalogs'].append({'provider': name, 'status': _catalog_error(exc, name, read),
                                      'searched': True, 'query': query})
            continue
        row = {'provider': name, 'status': 'checked', 'searched': True, 'query': query,
               'candidates': len(leads), 'verified_matches': 0}
        state['catalogs'].append(row)
        if leads:
            _verify_catalog_leads(asset, photos, state, leads, row, deadline, read)
            if _confirmed(state['materials']):
                state['resolution'] = name
                return


def _adobe_visual(client, asset, photos, data, state, read):
    name = 'Adobe Stock API'
    if not settings.adobe_stock_visual_search or not settings.adobe_stock_api_key.get_secret_value():
        return
    row = {'provider': name, 'method': 'visual', 'searched': False, 'verified_matches': 0}
    state['catalogs'].append(row)
    with read.lock:
        paused = read.catalog_paused.get(name)
    if paused and paused[0] > monotonic():
        row['status'] = paused[1]
        return
    deadline = monotonic() + 16
    try:
        if not data.startswith((b'\xff\xd8', b'\x89PNG')):
            data = photos.get(asset['sha256'])
            if not data:
                row['status'] = 'unsupported_image'
                return
        row['searched'] = True
        leads = adobe_stock(client, min(deadline, monotonic() + 9), image_data=data)
        row.update(status='checked', candidates=len(leads))
        _verify_catalog_leads(asset, photos, state, leads, row, deadline, read)
        if _confirmed(state['materials']):
            state['resolution'] = 'adobe_stock_visual'
    except NETWORK_ERRORS as exc:
        row['status'] = _catalog_error(exc, name, read)


def _blocking_gaps(state):
    gaps = state['gaps']
    blocked = []
    pages = [page for page in state['pages'] if not page.get('shared_reference')]
    complete_pages = [page for page in pages if page['status'] in {'checked', 'matched'}]
    verified = [link for link in state['web_matches'].values() if link.get('match_kind') in CONFIRMED_MATCHES]
    for page in pages:
        host = urlsplit(page['url']).hostname or ''
        high_priority = host in web_images.BACKIEE_HOSTS or host in web_images.STOCK_PAGES or any(
            host == site or host.endswith('.' + site) for site in LICENSE_SITES
        )
        if page['status'] in {'unavailable', 'incomplete'} and high_priority:
            blocked.append('priority_source_unavailable')
            break
    if any(page.get('source_failures') and any(link.get('checked_url') == page['url'] for link in verified)
           for page in state['pages']):
        blocked.append('original_source_unavailable')
    if any(link.get('terms_failed') for link in verified):
        blocked.append('licence_terms_incomplete')
    covered_by_catalog = state['text'] == 'checked' and any(row['status'] == 'checked' for row in state['catalogs'])
    if state['engines'] and not any(result != 'unavailable' for result in state['engines']):
        if not covered_by_catalog and not verified:
            blocked.append('reverse_search_unavailable')
    elif state['engines'] and 'unavailable' in state['engines'] and not verified and not complete_pages and not covered_by_catalog:
        blocked.append('reverse_candidates_unverified')
    if any(task['status'] in {'pending', 'deferred'} for task in state['queue'].values()):
        blocked.append('candidate_budget')
    blocked.extend(gap for gap in ('reverse_image_unavailable', 'linked_source_pending') if gap in gaps)
    if not complete_pages and not state['engines'] and state['commons'] not in commons.EXACT_COMPLETED:
        blocked.append('originals_not_checked')
    return blocked


def _verify_source(asset, intended_use, photos, url, read, state):
    started = monotonic()
    checks = _check_pages(asset, photos, [url], state, read, target_only=True)
    page = next(iter(checks['pages']), {})
    verified = [link for link in state['web_matches'].values() if link.get('match_kind') in CONFIRMED_MATCHES]
    if _confirmed(state['materials']):
        outcome = 'confirmed'
        state['resolution'] = 'provided_source'
        _remember_evidence(asset['sha256'], state['materials'])
    elif page.get('source_failures') or any(link.get('terms_failed') for link in verified):
        outcome = 'unavailable'
    elif verified:
        outcome = 'licence_unknown'
    elif page.get('possible_images'):
        outcome = 'possible'
    elif page.get('media_checked') and page.get('status') in {'checked', 'matched'}:
        outcome = 'mismatch'
    else:
        outcome = 'unavailable'
    if outcome != 'confirmed':
        state['resolution'] = 'not_resolved'
    state['seconds'] = round(monotonic() - started, 2)
    item = _outcome(asset, state, intended_use, photos.get(asset['sha256']),
                    'partial' if outcome == 'unavailable' else 'completed')
    item['source_check'] = {'status': outcome, 'url': url}
    return {'status': 'partial' if outcome == 'unavailable' else 'complete', 'total': 1,
            'checked': 1, 'items': [item], 'linked_check': checks}


def review_images(extraction: dict, intended_use: str, online: bool, ai_enabled: bool,
                  previews: dict[str, bytes] | None = None, *, report_previews: dict[str, bytes] | None = None,
                  reference: tuple[str, list[str | dict]] | None = None, original_images=None, use_cache=True,
                  image_id: str | None = None, image_reference: str | None = None, progress=None) -> dict:
    assets = [asset for asset in _assets(extraction) if image_id is None or asset['id'] == image_id]
    if progress:
        progress.update(detected=len(assets), phase='links' if online else 'extraction')
    if not assets:
        return {'status': 'no_images', 'total': 0, 'checked': 0, 'items': []}
    photos = report_previews or previews or {}
    states = {asset['sha256']: _state() for asset in assets}
    if not online:
        if progress:
            for asset in assets:
                progress.finish_image(asset['id'], confirmed=False, error=False)
        return {'status': 'local_only', 'total': len(assets), 'checked': 0, 'items': [
            _outcome(asset, _state(), intended_use, photos.get(asset['sha256']), 'disabled') for asset in assets
        ]}

    originals = original_images if original_images is not None else {}
    for asset in assets:
        sha = asset['sha256']
        if sha in originals:
            asset['_read_original'] = partial(originals.get, sha)
        states[sha]['image_input'] = {
            'comparison': (asset.get('hash_origin') or 'original') if sha in originals
                          else 'report_only' if sha in photos else 'missing',
            'original_available': sha in originals and asset.get('hash_origin') != 'pdf_export',
        }
    read = AuditWeb(use_cache=use_cache)
    if image_reference and image_id:
        return _verify_source(assets[0], intended_use, photos, image_reference, read, states[assets[0]['sha256']])
    slides = extraction.get('link_slides', {})
    urls = [{'url': url, 'slides': slides.get(url, [])} for url in extraction.get('links', [])]
    if reference:
        urls.extend(reference[1])
    if image_id and assets[0]['slides']:
        urls = [row for row in urls if isinstance(row, str) or not row.get('slides')
                or assets[0]['slides'].intersection(row['slides'])]
    link_started = monotonic()
    linked, findings = web_images.compare_links(assets, urls, photos, read=read, on_progress=progress.links if progress else None)
    linked['seconds'] = round(monotonic() - link_started, 3)
    if reference:
        linked['reference'] = reference[0]
    for asset in assets:
        sha, state = asset['sha256'], states[asset['sha256']]
        found = findings.get(sha, {})
        for page in linked['pages']:
            relevant = (asset['id'] in page.get('matched_images', []) or bool(asset['slides'].intersection(page.get('slides', [])))
                        or (len(assets) == 1 and image_id is None))
            if relevant:
                state['pages'].append(page)
                if page['status'] == 'pending':
                    state['gaps'].append('linked_source_pending')
        for material in found.get('materials', []):
            _record_match(state['materials'], material)
        for link in found.get('links', []):
            url = link['url']
            state['web_matches'][url] = merge_web_evidence(state['web_matches'].get(url), link)
            _enqueue_matched_leads(state, link)
        for page in state['pages']:
            transport = page.get('transport', {})
            retry = transport.get('retry_at')
            if retry and page['status'] == 'unavailable' and transport.get('http') not in {401, 403}:
                _enqueue_source(state, page['url'], 'page', 0, 'provided', 'provided_source')
                if task := state['queue'].get(source_key(page['url'])):
                    task.update(status='deferred', attempts=1, retry_at=retry)
        state['labels'].extend(found.get('labels', []))
        if _confirmed(state['materials']):
            state['resolution'] = 'provided_source'

    executable = _exiftool_executable()
    if progress:
        progress.update(phase='images')
    with httpx.Client(headers=HTTP_HEADERS, follow_redirects=False) as client, ThreadPoolExecutor(max_workers=3) as pool:
        def deterministic(asset):
            sha = asset['sha256']
            state = states[sha]
            started = monotonic()
            state['queue_deadline'] = started + 180
            stage_name, stage_started = None, started

            def stage(name):
                nonlocal stage_name, stage_started
                now = monotonic()
                if stage_name:
                    state['stage_seconds'][stage_name] = round(now - stage_started, 3)
                stage_name, stage_started = name, now
                if progress:
                    progress.image(asset['id'], name)

            try:
                if _confirmed(state['materials']):
                    return
                # Explicit links are an independent, current check. In particular
                # do not replace contradictory fresh evidence with cached evidence.
                stage('cache')
                if use_cache and (cached := _cached_evidence(sha)) and not state['materials']:
                    checked_at, materials = cached
                    if _confirmed(materials):
                        state['materials'].extend(materials)
                        state['cache'] = {'status': 'hit', 'checked_at': checked_at, 'verifier': CACHE_VERIFIER}
                        state['resolution'] = 'cache'
                        return
                state['cache'] = 'miss' if use_cache else 'bypassed'
                stage('metadata')
                _metadata(asset, originals, executable, state, photos, read)
                if not _confirmed(state['materials']) and any(task['reason'] == 'matched_web_copy'
                        and task['status'] == 'pending' for task in state['queue'].values()):
                    _drain_sources(asset, photos, state, read, monotonic() + settings.metadata_card_timeout_seconds)
                if _confirmed(state['materials']):
                    state['resolution'] = 'metadata'
                    return
                stage('commons')
                state['commons_detail'] = _commons_hash(client, monotonic() + 9, asset, state['materials'])
                state['commons'] = state['commons_detail']['status']
                if state['commons'] not in commons.EXACT_COMPLETED and state['commons'] != 'not_run':
                    state['gaps'].append('commons_unavailable')
                if _confirmed(state['materials']):
                    state['resolution'] = 'commons'
                    return
                stage('ocr')
                _watermark(asset, originals.get(sha) or photos.get(sha), photos, state, read)
                if _confirmed(state['materials']):
                    state['resolution'] = 'ocr_id'
                    return
                variant = None
                if previews is not None:
                    stage('yandex')
                    variant, input_kind = _search_variant(asset, originals, previews)
                    if variant:
                        state['image_input']['search'] = input_kind
                        state['image_input']['search_bytes'] = len(variant)
                        _reverse(asset, variant, photos, state, read, 'yandex')
                        if _confirmed(state['materials']):
                            state['resolution'] = 'yandex'
                            return
                    else:
                        state['gaps'].append('reverse_image_unavailable')
                if (state['ocr'].get('languages') and sha in originals
                        and not any(hint['kind'] == 'asset_id' for hint in state['ocr'].get('hints', ()))):
                    stage('ocr_extended')
                    _watermark(asset, originals.get(sha), photos, state, read, extended=True)
                    if _confirmed(state['materials']):
                        state['resolution'] = 'ocr_id'
                        return
                terms = (*state['watermark'], asset['description'], asset['metadata_hint'], *state['labels'],
                         asset['search_context'], asset['name'].rsplit('.', 1)[0])
                stage('text')
                _search_terms(client, asset, photos, state, terms, 22, 4)
                if _confirmed(state['materials']):
                    state['resolution'] = 'text'
                    return
                stage('catalogs')
                _search_catalogs(client, asset, photos, state, terms, read)
                if _confirmed(state['materials']):
                    return
                if previews is not None and variant:
                    if settings.adobe_stock_visual_search and settings.adobe_stock_api_key.get_secret_value():
                        stage('adobe')
                        _adobe_visual(client, asset, photos, variant, state, read)
                    if _confirmed(state['materials']):
                        return
                    stage('lens')
                    _reverse(asset, variant, photos, state, read, 'lens')
                    if _confirmed(state['materials']):
                        state['resolution'] = 'lens'
                        return
                    if settings.saucenao_api_key.get_secret_value():
                        stage('saucenao')
                        _reverse(asset, variant, photos, state, read, 'saucenao')
                        if _confirmed(state['materials']):
                            state['resolution'] = 'saucenao'
                            return
                stage('candidate_queue')
                _drain_sources(asset, photos, state, read, min(state['queue_deadline'], monotonic() + 24))
                if _confirmed(state['materials']):
                    state['resolution'] = 'candidate_queue'
            finally:
                stage(None)
                state['seconds'] = round(monotonic() - started, 2)
                if progress:
                    confirmed = _confirmed(state['materials'])
                    if confirmed:
                        progress.finish_image(asset['id'], confirmed=True, error=False)

        list(pool.map(deterministic, assets))
        remaining = [asset for asset in assets if not _confirmed(states[asset['sha256']]['materials'])]
        planning = {'status': 'disabled', 'queries': {}}
        if ai_enabled and remaining:
            if progress:
                progress.update(phase='ai')
            try:
                planning = plan_image_searches([
                    {'id': asset['id'], 'name': asset['name'], 'context': asset['search_context'][:360],
                     'description': asset['description'] or asset['metadata_hint'],
                     'source_titles': states[asset['sha256']]['labels'][:8],
                     'watermark': states[asset['sha256']]['watermark'],
                     'metadata': _ai_metadata(states[asset['sha256']])}
                    for asset in remaining[:12]
                ], intended_use)
            except NETWORK_ERRORS:
                planning = {'status': 'unavailable', 'queries': {}}

            def supplemental(asset):
                state = states[asset['sha256']]
                planned = planning['queries'].get(asset['id'], {})
                tried = {row['query'].casefold() for row in state['queries']}
                queries = [query for query in planned.get('terms', [planned.get('source')])
                           if isinstance(query, str) and _meaningful(query).casefold() not in tried]
                if not queries:
                    return
                if progress:
                    progress.image(asset['id'], 'ai')
                started = monotonic()
                _search_terms(client, asset, photos, state, queries, 14, 3)
                if not _confirmed(state['materials']):
                    _search_catalogs(client, asset, photos, state, queries, read)
                elapsed = round(monotonic() - started, 3)
                state['seconds'] += elapsed
                state['stage_seconds']['ai'] = elapsed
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
        else:
            state['resolution'] = 'not_resolved'
            state['blocking_gaps'] = _blocking_gaps(state)
            if not state['blocking_gaps']:
                status = 'completed'
            elif 'reverse_search_unavailable' in state['blocking_gaps']:
                status = 'failed'
            else:
                status = 'partial' if state['commons'] in commons.EXACT_COMPLETED or 'found' in state['engines'] else 'failed'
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
        if progress:
            progress.finish_image(asset['id'], confirmed=_confirmed(state['materials']), error=status == 'failed',
                                  matched=any(link.get('match_kind') in CONFIRMED_MATCHES for link in state['web_matches'].values()),
                                  incomplete=status in {'failed', 'partial'})

    return {'status': 'partial' if any(item['search_status'] != 'completed' for item in items) else 'complete',
            'total': len(assets), 'checked': sum(item['search_status'] == 'completed' for item in items),
            'model_status': planning['status'],
            'model_diagnostics': {key: planning[key] for key in ('status', 'provider', 'error_code') if key in planning},
            'linked_check': linked, 'items': items, 'checked_at': datetime.now(UTC).isoformat(timespec='seconds')}
