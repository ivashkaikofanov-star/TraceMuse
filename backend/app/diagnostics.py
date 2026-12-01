"""Local owner diagnostics. Network probes send only synthetic content."""

import argparse
import json
import os
import platform
import re
import socket
import ssl
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha1, sha256
from importlib.metadata import PackageNotFoundError, version
from io import BytesIO
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import getproxies

import httpx
from PIL import Image, ImageDraw

from .audits import get_audit, run_audit
from . import commons
from .config import BACKEND_DIR, settings
from .db import database_path, init_db
from .deepseek import (active_provider, connection_settings, has_key, list_models,
                       migrate_legacy_profile, provider_override, test_connection)
from .evidence import COMMONS_API, HTTP_HEADERS
from .extraction import presentation_links
from .license_evidence import _exiftool_executable
from .public_web import FetchError, fetch
from .report import render_pdf
from .reverse_search import _lens_python, search_previews
from .rights import _commons_hash, _outcome, _state
from .image_report import image_cards
from .watermark import ocr_readiness


def _exiftool():
    if not (executable := _exiftool_executable()):
        return 'not_configured', 'ExifTool не найден.'
    try:
        reply = subprocess.run([executable, '-ver'], capture_output=True, text=True, timeout=6, check=True)
        if re.fullmatch(r'\d+(?:\.\d+)+', reply.stdout.strip()):
            return 'ok', 'Версия ' + reply.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return 'error', 'ExifTool не смог вывести версию.'


def _ocr():
    result = ocr_readiness()
    message = {'unavailable': 'Tesseract не найден.', 'error': 'Не удалось получить языки Tesseract.',
               'ready': 'Русский и английский языки доступны.',
               'language_missing': 'Установите отсутствующие языки: ' + ', '.join(result['missing'])}
    return ('ok' if result['status'] == 'ready' else result['status'], message[result['status']], result)


def search_readiness():
    optional = {
        'Pexels': bool(settings.pexels_api_key.get_secret_value()),
        'Pixabay': bool(settings.pixabay_api_key.get_secret_value()),
        'Adobe Stock': bool(settings.adobe_stock_api_key.get_secret_value()),
        'SauceNAO': bool(settings.saucenao_api_key.get_secret_value()),
    }
    return {'ocr': ocr_readiness(), 'exiftool': bool(_exiftool_executable()), 'lens': _lens_python().is_file(),
            'optional_keys': optional, 'searxng': bool(settings.searxng_url), 'web_route': settings.web_route}


def _public_page():
    try:
        reply = fetch('https://backiee.com/terms-and-conditions', monotonic() + 15, 400_000)
    except FetchError as exc:
        return 'error', str(exc)
    if reply.content_type == 'text/html':
        return 'ok', 'Публичная страница условий загружена.'
    return 'error', 'Сервер вернул неожиданный тип страницы.'


def _commons():
    try:
        with httpx.Client(headers=HTTP_HEADERS, timeout=10, follow_redirects=False) as client:
            response = client.get(COMMONS_API, params={'action': 'query', 'meta': 'siteinfo', 'format': 'json'})
            response.raise_for_status()
            if response.json().get('query', {}).get('general'):
                return 'ok', 'Commons вернул ответ API.'
    except httpx.HTTPStatusError as exc:
        return 'error', f'HTTP {exc.response.status_code}'
    except (httpx.HTTPError, ValueError) as exc:
        return 'error', type(exc).__name__
    return 'error', 'Неожиданный ответ API.'


def commons_control():
    # These expectations are only used by the owner diagnostic command.
    controls = [('Autumn_Forest_and_wood_trees_01.jpg', 'cc_by'),
                ('Landscape_of_lake.jpg', 'cc_by_sa'),
                ('!_Bright_Lights_Ceiling_!.jpg', 'cc0')]
    results = []
    with httpx.Client(headers=HTTP_HEADERS, follow_redirects=False) as client:
        for filename, expected in controls:
            result = {'file': filename, 'expected': expected, 'status': 'unavailable'}
            results.append(result)
            try:
                info, material = commons.card(commons._file_url('File:' + filename), monotonic() + 12, fetch)
                result.update(card=material['url'], original=material.get('media_url'), author=material['author'],
                              dimensions=[info.get('width'), info.get('height')], size=info.get('size'))
                data = fetch(result['original'], monotonic() + 12, 10_000_000).data
                digest = sha1(data).hexdigest()
                result.update(sha1=digest, sha256=sha256(data).hexdigest(), imageinfo_sha1=info.get('sha1'),
                              imageinfo_match=digest == info.get('sha1'))
                state = _state()
                asset = {'id': 'control', 'name': filename, 'locations': [], 'sha1': digest, 'sha256': result['sha256']}
                detail = _commons_hash(client, monotonic() + 12, asset, state['materials'])
                item = _outcome(asset, state, 'commercial', None, 'completed')
                result.update(exact=detail, card_result=image_cards({'items': [item]})[0],
                              status='ok' if result['imageinfo_match'] and detail['status'] == 'licence_confirmed'
                              and item['rights']['category'] == expected else 'failed')
            except (ValueError, TypeError, httpx.HTTPError, OSError) as exc:
                result['error'] = str(exc) if isinstance(exc, FetchError) else type(exc).__name__
    return {'passed': sum(result['status'] == 'ok' for result in results), 'total': len(controls), 'files': results}


def search_checks() -> list[dict]:
    with Image.new('RGB', (512, 384), '#142238') as image, BytesIO() as stream:
        draw = ImageDraw.Draw(image)
        draw.ellipse((170, 115, 346, 291), fill='#fb8949')
        draw.rectangle((50, 46, 72, 332), fill='#fff4d1')
        image.save(stream, 'JPEG', quality=90)
        sample = stream.getvalue()
    digest = sha256(sample).hexdigest()

    def reverse(provider):
        result = search_previews({digest: sample}, provider=provider)[digest]
        attempt = result.attempts[-1]
        return attempt['status'], attempt.get('message') or f'Страниц найдено: {len(result.matches)}.', attempt.get('details')

    checks = {'Яндекс.Картинки': lambda: reverse('yandex'), 'Google Lens': lambda: reverse('lens'),
              'Wikimedia Commons': _commons, 'ExifTool': _exiftool, 'Tesseract OCR': _ocr,
              'Загрузка публичных страниц': _public_page}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {name: pool.submit(check) for name, check in checks.items()}
        results = []
        for name, future in futures.items():
            status, message, *details = future.result()
            check = {'name': name, 'status': status, 'message': message}
            if details and details[0]:
                check['details'] = details[0]
            results.append(check)
        return results


def _audit_summary(audit):
    if not audit:
        return {'available': False}
    result = audit['result']
    review = result.get('image_review') or {}
    def host(value):
        return urlsplit(value).hostname if isinstance(value, str) and value else None
    items = []
    for item in review.get('items', []):
        data = item.get('diagnostics', {})
        items.append({
            'id': item.get('id'), 'locations': item.get('locations'), 'status': item.get('search_status'),
            'rights': (item.get('rights') or {}).get('category'), 'source_host': host(item.get('source_url')),
            'matches': [{'host': host(link.get('url')), 'match': link.get('match_kind'),
                         'terms_failed': bool(link.get('terms_failed')), 'license_conflict': bool(link.get('license_conflict')),
                         'source_type': link.get('source_type')} for link in item.get('web_matches', [])],
            'reverse': [{key: row.get(key) for key in ('provider', 'status', 'message', 'returned', 'usable', 'details',
                                                       'pages_checked', 'media_checked', 'verified_matches',
                                                       'licence_confirmed', 'indexed_sources')}
                        for row in item.get('reverse_attempts', [])],
            'pages': [{'host': host(page.get('url')), 'status': page.get('status'), 'reason': page.get('reason'),
                       'media_checked': page.get('media_checked'), 'transport': page.get('transport')}
                      for page in data.get('pages', [])],
            'candidates': len(data.get('candidates', [])), 'commons': data.get('commons'),
            'commons_detail': data.get('commons_detail'),
            'image': {key: data.get(key) for key in ('sha1', 'sha256', 'format', 'width', 'height')},
            'image_input': data.get('image_input'),
            'source_check': (item.get('source_check') or {}).get('status'),
            'text': data.get('text'), 'gaps': data.get('gaps'), 'resolution': data.get('resolution'),
            'metadata': (data.get('metadata') or {}).get('status'),
            'blocking_gaps': data.get('blocking_gaps'), 'catalogs': data.get('catalogs'),
            'watermark': data.get('watermark'), 'ocr': data.get('ocr'),
            'queue': data.get('queue_counts', {}),
            'matched_media': sorted({name for value in data.get('matched_media', ()) if (name := host(value))}),
            'search_counts': {name: data[name] for name in ('raw_candidates', 'filtered_candidates', 'checked_candidates',
                              'pending_candidates', 'deferred_candidates', 'metadata_source_leads', 'license_rejections')
                              if name in data},
            'query_count': len(data.get('queries', [])), 'seconds': data.get('seconds'),
            'stage_seconds': data.get('stage_seconds', {}),
        })
    provider_totals = {}
    stages = Counter()
    raw_items = review.get('items', [])
    for item in raw_items:
        data = item.get('diagnostics', {})
        stages.update(data.get('stage_seconds', {}))
        for attempt in [*item.get('reverse_attempts', []), *data.get('catalogs', [])]:
            name = attempt.get('provider')
            if not name:
                continue
            totals = provider_totals.setdefault(name, {'attempts': 0, 'candidates': 0, 'verified_matches': 0, 'statuses': {}})
            totals['attempts'] += bool(attempt.get('searched', True))
            totals['candidates'] += attempt.get('returned') or attempt.get('candidates') or 0
            totals['verified_matches'] += attempt.get('verified_matches') or 0
            status = attempt.get('status') or 'unknown'
            totals['statuses'][status] = totals['statuses'].get(status, 0) + 1
    match_kinds = {'bytes', 'pixels', 'transformed'}
    matches = [{link.get('url') for link in item.get('web_matches', []) if link.get('match_kind') in match_kinds}
               | ({item['source']['url']} if (item.get('source') or {}).get('match_kind') in match_kinds else set())
               for item in raw_items]
    pages = review.get('linked_check', {}).get('pages', [])
    inspected = [*pages, *(page for item in raw_items for page in item.get('diagnostics', {}).get('pages', []))]
    failed_routes = {(page.get('url'), transport.get('mode'), transport.get('http') or transport.get('category'))
                     for page in inspected if page.get('status') in {'unavailable', 'incomplete'}
                     and (transport := page.get('transport'))}
    network_errors = Counter(category for _, _, category in failed_routes if category is not None)
    confirmed = sum(bool(item.get('source')) and (item.get('rights') or {}).get('category') != 'public_domain_mark'
                    for item in raw_items)
    offline = not result.get('options', {}).get('online_search')
    metrics = {
        'images': len(raw_items),
        'originals_available': sum(bool((item['image_input'] or {}).get('original_available',
                                         (item['image_input'] or {}).get('comparison') == 'original')) for item in items),
        'images_with_ocr_hints': sum(bool(item['watermark']) for item in items),
        'images_with_metadata': sum(bool(item.get('diagnostics', {}).get('metadata', {}).get('fields')) for item in raw_items),
        'queries': (sum(item['query_count'] for item in items) + sum(row['attempts'] for row in provider_totals.values())
                    + sum(item['commons'] not in {None, 'not_started', 'not_run'} for item in items)),
        'candidates': sum(item['candidates'] for item in items),
        'pages_checked': len({page['url'] for page in inspected
                              if page.get('url') and page.get('status') in {'checked', 'matched'}}),
        'verified_matches': sum(map(len, matches)),
        'images_matched': sum(bool(found) for found in matches),
        'conditions_confirmed': confirmed,
        'official_cards_confirmed': sum((item.get('source') or {}).get('provenance') in {'official_catalog', 'official_catalog_api'}
                                        for item in raw_items),
        'unknown': len(raw_items) - confirmed,
        'conflicts': sum(any(link.get('license_conflict') for link in item.get('web_matches', []))
                         or (item.get('rights') or {}).get('label') == 'Противоречивые сведения об изображении' for item in raw_items),
        'technical_errors': sum(item['status'] in {'partial', 'failed'} for item in items) if not offline else 0,
        'network_errors': {str(key): count for key, count in network_errors.items()},
        'providers': provider_totals,
        'stage_seconds': {name: round(value, 3) for name, value in stages.items()},
        'timings': result.get('timings', {}),
        'links': {key: value for key, value in review.get('linked_check', {}).items() if key not in {'pages', 'reference'}},
    }
    return {'available': True, 'options': result.get('options', {}), 'build': result.get('build'),
            'model': review.get('model_diagnostics') or {'status': review.get('model_status')},
            'images': items, 'metrics': metrics}


def _version(name):
    try:
        return version(name)
    except PackageNotFoundError:
        return 'not_installed'


def _environment():
    try:
        repo = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=BACKEND_DIR, capture_output=True,
                              text=True, timeout=5, check=True).stdout.strip()
        dirty = bool(subprocess.run(['git', 'status', '--porcelain'], cwd=BACKEND_DIR,
                                    capture_output=True, text=True, timeout=5, check=True).stdout)
    except (OSError, subprocess.SubprocessError):
        repo, dirty = None, None
    roots = len(ssl.enum_certificates('ROOT')) if os.name == 'nt' else None
    frontend = BACKEND_DIR.parent / 'frontend/dist/index.html'
    db = database_path().resolve()
    try:
        db_location = db.relative_to(BACKEND_DIR.parent).as_posix()
    except ValueError:
        db_location = f'<external>/{db.name}'
    return {'platform': platform.system(), 'python': platform.python_version(), 'virtualenv': bool(os.sys.prefix != os.sys.base_prefix),
            'git_head': repo, 'git_dirty': dirty, 'windows_root_count': roots, 'proxy_configured': bool(getproxies()),
            'lens_venv': _lens_python().is_file(), 'browser_override': bool(os.getenv('TRACEMUSE_LENS_BROWSER')),
            'frontend_built': frontend.is_file(),
            'frontend_index_sha256': sha256(frontend.read_bytes()).hexdigest() if frontend.is_file() else None,
            'database': db_location,
            'search_readiness': search_readiness(),
            'packages': {name: _version(name) for name in ('fastapi', 'httpx', 'PicImageSearch', 'pillow', 'extruct')}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-id', type=int, default=24)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--ai-search', action='store_true')
    parser.add_argument('--commons-control', action='store_true')
    parser.add_argument('--presentation', type=Path)
    parser.add_argument('--reference', type=Path)
    parser.add_argument('--pdf', type=Path)
    args = parser.parse_args()
    if args.commons_control:
        print(json.dumps({'environment': _environment(), 'commons_control': commons_control()}, ensure_ascii=True, indent=2))
        return
    if args.presentation and not args.live or (args.reference or args.pdf or args.ai_search) and not args.presentation:
        parser.error('--presentation requires --live, --reference and --pdf require --presentation')
    init_db()
    migrate_legacy_profile()
    report = {'environment': _environment(), 'audit': _audit_summary(get_audit(args.audit_id, diagnostic=True))}
    provider = active_provider()
    info = {'provider': provider, 'overridden': bool(provider_override())}
    if provider != 'off':
        config = connection_settings(provider)
        hostname = urlsplit(config['base_url']).hostname
        info.update(host=hostname, saved_key=has_key(provider), model=config['model'], tls_compatibility=config['tls_compatibility'])
        if args.live and hostname:
            try:
                resolved = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
                info['address_families'] = sorted({row[0].name for row in resolved})
            except OSError:
                info['address_families'] = []
            model_reply = list_models(provider)
            generation = test_connection(provider, check_text=True)
            info['models'] = {'status': model_reply['status'], 'code': model_reply.get('code'),
                              'count': len(model_reply.get('models', [])),
                              'selected_present': config['model'] in model_reply.get('models', [])}
            info['generation'] = {key: generation.get(key) for key in ('status', 'code', 'stages')}
    report['ai'] = info
    if args.live:
        report['search'] = search_checks()
    if args.presentation:
        reference = None
        if args.reference:
            with args.reference.open('rb') as file:
                reference = ('reference.pptx', presentation_links(file, located=True))
        with args.presentation.open('rb') as file:
            row = run_audit(file, args.presentation.name, True, args.ai_search, 'commercial',
                            reference=reference, use_cache=False)
        audit = get_audit(row['id'], diagnostic=True)
        report['new_audit'] = _audit_summary(audit)
        if args.pdf:
            args.pdf.write_bytes(render_pdf(audit))
    print(json.dumps(report, ensure_ascii=True, indent=2))


if __name__ == '__main__':
    main()
