"""Local owner diagnostics. Network probes send only synthetic content."""

import argparse
import json
import os
import platform
import re
import socket
import ssl
import subprocess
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
from .config import BACKEND_DIR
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
                         'terms_failed': bool(link.get('terms_failed'))} for link in item.get('web_matches', [])],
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
            'query_count': len(data.get('queries', [])), 'seconds': data.get('seconds'),
        })
    return {'available': True, 'options': result.get('options', {}), 'build': result.get('build'), 'images': items}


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
            'ocr': ocr_readiness(),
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
