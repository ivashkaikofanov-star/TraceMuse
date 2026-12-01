"""Submit image previews to the configured reverse image search engines."""

import asyncio
import json
import mimetypes
import os
import re
import ssl
import subprocess
from html import unescape
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from lxml import etree, html
from PicImageSearch import Yandex
from PicImageSearch.exceptions import ParsingError

from .config import BACKEND_DIR, settings
from .evidence import _plain, _read
from .license_evidence import host_matches, unsplash_id
from .public_web import FetchError, _route, public_url, retry_after
from .stock_sources import STOCK_SOURCES, card_identity

YANDEX_HOSTS = {'yandex.ru', 'www.yandex.ru', 'yandex.com', 'www.yandex.com', 'ya.ru'}
LENS_HOSTS = {'lens.google.com', 'www.google.com', 'google.com'}
NAMES = {'yandex': 'Яндекс', 'lens': 'Google Lens', 'saucenao': 'SauceNAO', 'bright_data': 'Bright Data'}
SAUCENAO_URL = 'https://saucenao.com/search.php'
LENS_DIR = BACKEND_DIR / '.venv-lens'
LENS_WORKER = BACKEND_DIR / 'lens_worker.py'
MAX_RESULTS = 40
_RATE_LIMIT = {}
_COOLDOWN_REASON = {}
_RATE_LOCK = Lock()
LICENSE_SITES = ('commons.wikimedia.org', 'freepik.com', 'unsplash.com', 'pexels.com', 'pixabay.com', 'flickr.com',
                 *(host for source in STOCK_SOURCES.values() for host in sorted(source.hosts) if not host.startswith('www.')))
IGNORED_SITES = ('storage.googleapis.com', 'vk.ru', 'vk.com', 'mavink.com', 'sprashivalka.com', 'pinimg.com',
                 'yandex.ru', 'yandex.com', 'yandex.net', 'ya.ru', 'ai.google', 'lens.google.com',
                 'images.google.com', 'www.google.com')


class SearchError(ValueError):
    def __init__(self, status: str, message: str, wait: float = 0, *, details=None):
        super().__init__(message)
        self.status = status
        self.wait = wait
        self.details = details or {}


@dataclass
class SearchResult:
    status: str
    matches: list[dict]
    attempts: list[dict]
    provider: str = ''


def _url(value):
    if isinstance(value, str) and value.startswith('//'):
        value = 'https:' + value
    return public_url(value)


def _match(title, page, thumbnail=None):
    if not (url := _url(page)):
        return None
    return {'title': _plain(title, 180) or urlsplit(url).hostname, 'url': url,
            'thumbnail': _url(thumbnail) or ''}


def _unique(matches, *, limit=MAX_RESULTS, media_aware=False):
    unique = {}
    for row in matches:
        if not row:
            continue
        page = source_key(row['url']) if row.get('url') else None
        key = (page, row.get('original_image'), row.get('thumbnail')) if media_aware else page
        first = unique.setdefault(key, row.copy())
        if positions := row.get('positions'):
            first['positions'] = sorted(set(first.get('positions', ())) | set(positions))
    return list(unique.values())[:limit]


def source_url(value, *, reverse=False):
    if not (url := _url(value)):
        return None
    parsed = urlsplit(url)
    host, path = parsed.hostname, unquote(parsed.path)
    if (any(host_matches(host, domain) for domain in IGNORED_SITES)
            or re.search(r'(?:^|\.)pinterest\.[a-z]+(?:\.[a-z]{2})?$', host, re.I)
            or re.search(r'(?:^|\.)(?:sso|passport|accounts|login|auth)\.', host)
            or re.search(r'/(?:login|signin|sign-in|oauth|authorize|showcaptcha)(?:/|$)', path, re.I)):
        return None
    if reverse and (path == '/' or re.search(
        r'/(?:tags?|categor(?:y|ies)|search|discover|gallery|galleries)(?:/|$)', path, re.I
    )):
        return None
    if reverse and host_matches(host, 'unsplash.com') and path.startswith(('/collections/', '/topics/')):
        return None
    if reverse and host_matches(host, 'freepik.com') and not re.search(
        r'/[^/]+_\d+\.htm/?$', path
    ) and not host.startswith('img.'):
        return None
    if reverse and host == 'commons.wikimedia.org' and not path.startswith('/wiki/File:'):
        return None
    if reverse and any(host in source.hosts for source in STOCK_SOURCES.values()) and not card_identity(url):
        return None
    query = [part for part in parsed.query.split('&') if not unquote(part.partition('=')[0]).lower().startswith('utm_')
             and unquote(part.partition('=')[0]).lower() not in {'fbclid', 'gclid', 'yclid'}]
    return urlunsplit(parsed._replace(query='&'.join(query), fragment=''))


def source_key(url):
    parsed = urlsplit(url)
    host, path = parsed.hostname.removeprefix('www.'), unquote(parsed.path.rstrip('/'))
    if identity := card_identity(url):
        return 'stock_card', *identity
    if any(host_matches(host, domain) for domain in ('freepik.com', 'magnific.com')) and not host.startswith('img.'):
        if card := re.search(r'/(free|premium)-(photo|vector|psd)/[^/]+_(\d+)\.htm$', path):
            return 'freepik/magnific', card[1], card[2], card[3]
    if host == 'pexels.com' and (card := re.fullmatch(r'/(?:[a-z-]+/)?photo/[^/]*?(\d+)', path)):
        return host, 'photo', card[1]
    if host == 'flickr.com':
        if card := re.fullmatch(r'/photos/[^/]+/(\d+)', path):
            return host, 'photo', card[1]
        photo_id = dict(parse_qsl(parsed.query)).get('id', '')
        if path == '/photo.gne' and re.fullmatch(r'\d{1,24}', photo_id):
            return host, 'photo', photo_id
    if photo_id := unsplash_id(url):
        return 'unsplash.com', 'photo', photo_id
    if host == 'backiee.com' and (card := re.fullmatch(r'/wallpaper/[^/]+/(\d+)', path)):
        return host, 'wallpaper', card[1]
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    query = sorted(pairs) if len({key for key, _ in pairs}) == len(pairs) else pairs
    return host, parsed.path.rstrip('/'), tuple(query)


def license_links(matches):
    """Rank material cards and keep useful leads from independent domains."""
    ranked = []
    for row in matches:
        if not (url := source_url(row.get('url'), reverse=True)):
            continue
        parsed = urlsplit(url)
        priority = next((i for i, domain in enumerate(LICENSE_SITES) if host_matches(parsed.hostname, domain)),
                        len(LICENSE_SITES))
        card = bool(card_identity(url) or re.search(
            r'/(?:wiki/File:|photos?/[^/?]+|wallpaper/[^/?]+|(?:free|premium)-(?:photo|vector|psd)/[^/?]+)',
            unquote(parsed.path), re.I,
        ))
        ranked.append((not card, priority, row | {'url': url}))
    ranked.sort(key=lambda item: item[:2])
    return _unique([row for _, _, row in ranked], limit=None, media_aware=True)


def _http_status(code):
    if code == 429:
        raise SearchError('rate_limited', 'Сервис ограничил частоту запросов.')
    if code >= 400:
        raise SearchError('unavailable', f'Сервис ответил HTTP {code}.')


def _captcha(url):
    return bool(re.search(r'/(?:showcaptcha|captcha|checkcaptcha|sorry)(?:/|[?&#]|$)', str(url), re.I))


async def _yandex_request(request):
    if _captcha(request.url):
        raise SearchError('captcha', 'Яндекс запросил капчу.')
    if request.url.scheme != 'https' or request.url.host not in YANDEX_HOSTS:
        raise SearchError('unavailable', 'Яндекс перенаправил запрос на другой сайт.')


async def _yandex_response(response):
    if _captcha(response.url) or _captcha(response.headers.get('location', '')):
        raise SearchError('captcha', 'Яндекс запросил капчу.')
    if response.status_code == 429:
        raise SearchError('rate_limited', 'Сервис ограничил частоту запросов.',
                          retry_after(response.headers.get('retry-after', '')) or 30)
    if response.is_redirect:
        return
    length = response.headers.get('content-length', '')
    if length.isdecimal() and len(length) < 12 and int(length) > 6_000_000:
        raise SearchError('unavailable', 'Ответ Яндекса слишком большой.')
    body = await response.aread()
    if re.search(rb'(?i)<(?:title|form)[^>]*>(?:\s*captcha)|\bSmartCaptcha-(?:Form|Checkbox)\b|'
                 rb'<form[^>]+(?:action="[^"]*/(?:checkcaptcha|showcaptcha)|(?:id|class)="[^"]*captcha)', body):
        raise SearchError('captcha', 'Яндекс запросил капчу.')
    _http_status(response.status_code)


async def _search_yandex(image_path):
    try:
        mode, proxy = _route(urlsplit('https://yandex.ru/'))
    except FetchError as exc:
        raise SearchError('not_configured', str(exc), details=exc.transport) from exc
    async with asyncio.timeout(16):
        async with httpx.AsyncClient(timeout=httpx.Timeout(12, connect=4), follow_redirects=True,
                                     proxy=proxy, trust_env=mode != 'direct',
                                     max_redirects=4, event_hooks={'request': [_yandex_request],
                                                                    'response': [_yandex_response]}) as client:
            try:
                result = await Yandex(client=client, base_url='https://yandex.ru').search(file=image_path)
            except ParsingError as exc:
                if "Failed to extract search results" in str(exc):
                    return [], {'mode': mode}
                raise SearchError('unavailable', 'Яндекс вернул страницу в неожиданном формате.') from None
    matches = []
    for position, row in enumerate(result.raw, 1):
        media = row.origin.get('originalImage')
        original = _url(media.get('url')) if isinstance(media, dict) else None
        thumbnail = _url(row.thumbnail) or ''
        match = _match(row.title, row.url, thumbnail)
        if not match and (original or thumbnail):
            match = {'url': '', 'title': _plain(row.title, 180), 'thumbnail': thumbnail}
        if not match:
            continue
        if original:
            match['original_image'] = original
        if description := _plain(row.content, 160):
            match['description'] = description
        matches.append(match | {'positions': [position]})
    return _unique(matches, limit=None, media_aware=True), {'mode': mode, 'raw_candidates': len(result.raw)}


def _yandex(image_path):
    return asyncio.run(_search_yandex(image_path))


def _lens_python():
    return LENS_DIR / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def _lens(image_path):
    python = _lens_python()
    if not python.is_file():
        raise SearchError('not_configured', 'Резерв Google Lens ещё не установлен.')
    result = subprocess.run([str(python), '-I', str(LENS_WORKER), str(image_path)], capture_output=True,
                            timeout=settings.lens_timeout_seconds, encoding='utf-8', errors='replace', check=False,
                            env={**os.environ, 'TRACEMUSE_LENS_BUDGET': str(settings.lens_timeout_seconds)})
    if result.returncode or not result.stdout.strip():
        raise SearchError('unavailable', 'Процесс Google Lens завершился с ошибкой.')
    payload = json.loads(result.stdout.splitlines()[-1])
    status = payload['status']
    details = payload.get('details') or {}
    messages = {
        'certificate_error': 'Chromium не смог проверить сертификат Google Lens.',
        'not_configured': 'Для Google Lens требуется установить Chromium.',
        'missing_dependency': 'В окружении Google Lens отсутствует google-lens-pro или его зависимость.',
        'no_usable_results': 'Google Lens вернул только служебные ссылки.',
        'navigation_failed': 'После загрузки не появилась страница результатов Google Lens.',
        'access_limited': 'Google Lens ограничил автоматический доступ.',
        'captcha': 'Google Lens запросил капчу.',
        'access_denied': 'Google Lens ограничил автоматический доступ (HTTP 403).',
        'rate_limited': 'Google Lens ограничил частоту запросов.',
        'network_error': 'Сетевой запрос Google Lens не завершился.',
        'parser_incompatible': 'Карточки источников Google Lens не распознаны до конца ожидания.',
        'unavailable': 'Google Lens не вернул доступную выдачу.',
    }
    if status in messages:
        reason = 'not_configured' if status == 'missing_dependency' else status
        wait = 120 if status in {'certificate_error', 'not_configured', 'missing_dependency', 'access_denied'} else (
            60 if status in {'rate_limited', 'captcha', 'access_limited'} else 0)
        raise SearchError(reason, messages[status], wait, details=details)
    matches = _unique([_match(row.get('title'), url, row.get('thumbnail'))
                       for row in payload['matches'][:MAX_RESULTS] if isinstance(row, dict)
                       and (url := source_url(row.get('url'), reverse=True))])
    if status == 'found' and not matches:
        raise SearchError('no_usable_results', 'В выдаче Google Lens не осталось пригодных для проверки страниц.',
                          details=details | {'usable': 0, 'returned': len(payload['matches'])})
    return matches, details


def _saucenao(image_path):
    key = settings.saucenao_api_key.get_secret_value().strip()
    if not key:
        raise SearchError('not_configured', 'Для SauceNAO нужен ключ API.')
    mime = mimetypes.guess_type(image_path.name)[0] or 'image/jpeg'
    with httpx.Client(timeout=httpx.Timeout(12, connect=4), follow_redirects=False) as client, image_path.open('rb') as image:
        fields = {'api_key': key, 'output_type': '2', 'numres': '8', 'db': '999'}
        with client.stream('POST', SAUCENAO_URL, data=fields, files={'file': (image_path.name, image, mime)}) as response:
            status = response.status_code
            if status == 429:
                raise SearchError('rate_limited', 'SauceNAO ограничил частоту запросов.',
                                  retry_after(response.headers.get('Retry-After', '')) or 60)
            if status == 403:
                raise SearchError('access_denied', 'SauceNAO отклонил запрос (HTTP 403).', 120)
            if status != 200:
                raise SearchError('unavailable', f'SauceNAO ответил HTTP {status}.')
            body = bytearray()
            for chunk in response.iter_bytes(32_768):
                if len(body) + len(chunk) > 500_000:
                    raise SearchError('unavailable', 'Ответ SauceNAO превысил допустимый размер.')
                body.extend(chunk)
    payload = json.loads(body)
    header, rows = payload.get('header'), payload.get('results')
    if not isinstance(header, dict):
        raise SearchError('parser_incompatible', 'SauceNAO вернул ответ в неожиданном формате.')
    if header.get('status') != 0:
        limited = header.get('short_remaining') == 0 or header.get('long_remaining') == 0
        raise SearchError('rate_limited' if limited else 'unavailable', 'SauceNAO не выполнил поиск.', 60 if limited else 0)
    if not isinstance(rows, list):
        raise SearchError('parser_incompatible', 'SauceNAO не вернул список результатов.')
    matches = []
    for row in rows[:8]:
        if not isinstance(row, dict) or not isinstance(data := row.get('data'), dict):
            continue
        if not isinstance(info := row.get('header'), dict) or not isinstance(urls := data.get('ext_urls'), list):
            continue
        title = data.get('title') or data.get('source') or info.get('index_name')
        for value in urls[:3]:
            if url := source_url(value, reverse=True):
                matches.append(_match(title, url, info.get('thumbnail')))
    return _unique(matches), {name: value for name in ('short_remaining', 'long_remaining')
                              if isinstance(value := header.get(name), int)}


def _bright_candidates(data):
    if not isinstance(data, dict):
        return []
    blocks = [data]
    for name in ('data', 'results', 'lens'):
        if isinstance(block := data.get(name), dict):
            blocks.append(block)
    matches = []
    for block in blocks:
        for name in ('exact_matches', 'visual_matches', 'organic', 'items', 'results'):
            rows = block.get(name)
            if not isinstance(rows, list):
                continue
            for row in rows[:MAX_RESULTS]:
                if not isinstance(row, dict):
                    continue
                image = row.get('thumbnail') or row.get('image')
                if isinstance(image, dict):
                    image = image.get('url') or image.get('src')
                matches.append(_match(row.get('title') or row.get('name'),
                                      row.get('link') or row.get('url'), image))
    return _unique(matches)


def _bright_settings():
    return (settings.bright_data_proxy_user.strip(), settings.bright_data_proxy_password.get_secret_value())


def bright_data_configured():
    return all(_bright_settings())


def _lens_result_url(location):
    url = urljoin('https://lens.google.com/v3/upload', location)
    parsed = urlsplit(url)
    normalized = _url(url)
    if not normalized or parsed.scheme != 'https' or parsed.hostname not in LENS_HOSTS:
        raise SearchError('unavailable', 'Bright Data не вернул ссылку на выдачу Google Lens.')
    if _captcha(normalized):
        raise SearchError('captcha', 'Поисковик запросил капчу через Bright Data.')
    if parsed.path == '/v3/upload':
        raise SearchError('unavailable', 'Bright Data не вернул ссылку на выдачу Google Lens.')
    args = dict(parse_qsl(parsed.query, keep_blank_values=True))
    args.update(brd_json='1', brd_lens='exact_matches')
    return urlunsplit(parsed._replace(query=urlencode(args), fragment=''))


def _bright_data(image_path):
    proxy = httpx.Proxy('http://brd.superproxy.io:44445', auth=_bright_settings())
    verify = ssl.create_default_context()
    if settings.bright_data_ca_file:
        verify.load_verify_locations(cafile=settings.bright_data_ca_file)
    session = {'x-brd-session': uuid4().hex}
    with httpx.Client(proxy=proxy, verify=verify, timeout=httpx.Timeout(15, connect=5),
                      follow_redirects=False) as client:
        mime = mimetypes.guess_type(image_path.name)[0] or 'application/octet-stream'
        with image_path.open('rb') as file:
            response = client.post('https://lens.google.com/v3/upload', headers=session,
                                   files={'encoded_image': ('image' + image_path.suffix.lower(), file, mime)})
        _http_status(response.status_code)
        if (location := response.headers.get('location')):
            with client.stream('GET', _lens_result_url(location),
                               headers={**session, 'x-unblock-data-format': 'parsed_light'}) as reply:
                _http_status(reply.status_code)
                if reply.is_redirect:
                    if _captcha(reply.headers.get('location', '')):
                        raise SearchError('captcha', 'Поисковик запросил капчу через Bright Data.')
                    raise SearchError('unavailable', 'Bright Data перенаправил запрос вместо выдачи.')
                data = bytearray()
                for chunk in reply.iter_bytes(32_768):
                    if len(data) + len(chunk) > 2_000_000:
                        raise SearchError('unavailable', 'Ответ Bright Data слишком большой.')
                    data.extend(chunk)
                return _bright_candidates(json.loads(data))
        return _bright_candidates(response.json())


def _attempt(provider, engine, image_path):
    with _RATE_LOCK:
        if _RATE_LIMIT.get(provider, 0) > monotonic():
            return SearchResult('unavailable', [],
                                [{'provider': provider, 'status': 'paused',
                                  'message': 'Повторные запросы временно приостановлены.',
                                  'details': {'previous_status': _COOLDOWN_REASON.get(provider)}}], provider)
    try:
        result = engine(image_path)
        matches, details = result if isinstance(result, tuple) else (result, {})
        status = 'found' if matches else 'no_results'
        attempt = {'provider': provider, 'status': status}
        if details:
            attempt['details'] = details
        return SearchResult(status, matches, [attempt], provider)
    except SearchError as exc:
        if exc.wait:
            with _RATE_LOCK:
                _RATE_LIMIT[provider] = monotonic() + exc.wait
                _COOLDOWN_REASON[provider] = exc.status
        attempt = {'status': exc.status, 'message': str(exc)}
        if exc.details:
            attempt['details'] = exc.details
    except (TimeoutError, subprocess.TimeoutExpired, httpx.TimeoutException):
        attempt = {'status': 'unavailable', 'message': 'Время ожидания истекло.'}
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        attempt = {'status': 'unavailable', 'message': 'Сервис не вернул доступную выдачу.'}
    return SearchResult('unavailable', [], [{'provider': provider, **attempt}], provider)


def _lookup(image_path):
    primary = _attempt('yandex', _yandex, image_path)
    if primary.matches:
        return primary
    fallback = _attempt('lens', _lens, image_path)
    return SearchResult(fallback.status if fallback.matches else (
        'no_results' if primary.status == fallback.status == 'no_results' else 'unavailable'
    ), fallback.matches, primary.attempts + fallback.attempts, fallback.provider)


def search_image(image_path: str | Path) -> list[dict[str, str]]:
    """Return JSON-ready rows with title, url and thumbnail for a local image."""
    path = Path(image_path).resolve(strict=True)
    if not path.is_file():
        raise IsADirectoryError(path)
    return [{'title': row['title'], 'url': row.get('url') or row.get('original_image') or row['thumbnail'],
             'thumbnail': row['thumbnail']} for row in _lookup(path).matches]


def search_previews(previews: dict[str, bytes], *, provider: str | None = None) -> dict[str, SearchResult]:
    with TemporaryDirectory(prefix='tracemuse-reverse-') as directory, ThreadPoolExecutor(max_workers=2) as pool:
        def search(item):
            index, (sha, data) = item
            extension = ('.png' if data.startswith(b'\x89PNG') else
                         '.webp' if data.startswith(b'RIFF') and data[8:12] == b'WEBP' else '.jpg')
            path = Path(directory) / f'{index}{extension}'
            path.write_bytes(data)
            if provider is None:
                return sha, _lookup(path)
            engines = {'yandex': _yandex, 'lens': _lens, 'saucenao': _saucenao}
            return sha, _attempt(provider, engines[provider], path)
        return dict(pool.map(search, enumerate(previews.items())))
