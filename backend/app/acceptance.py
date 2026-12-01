"""Generate verified Commons fixtures and exercise TraceMuse over real HTTP."""

import argparse
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from hashlib import sha1, sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from threading import Thread
from time import monotonic, sleep
from zipfile import BadZipFile, ZipFile

import httpx
import uvicorn
from PIL import Image
from pypdf import PdfReader

from . import commons
from .config import BACKEND_DIR, settings
from .diagnostics import _audit_summary
from .public_web import fetch
from .reverse_search import source_key
from .visual_match import normalized

# Independent test expectations. Production search does not import this module.
CONTROLS = (
    ('Autumn_Forest_and_wood_trees_01.jpg', 'cc_by', 'Scott Wylie',
     'fe8e6a7b9faa6d17bb1bd197abf97c468626aa8080218502dbd053f9f68ba0b0'),
    ('Landscape_of_lake.jpg', 'cc_by_sa', 'Toad40',
     '767c613bc8ac891b42ab2f4beb122c3460b4eb023c25c10fae93034b7741a7be'),
    ('!_Bright_Lights_Ceiling_!.jpg', 'cc0', 'Accusedtoppat',
     '3d827f1b6f588ec1d897d2a52ee5b2f8ea848d0f35736a9377ad0a9760dd5436'),
)
GLOBAL_SHA256 = 'ce1ee4de87e85b335a1cb10732a664417db7cb78a1b4e03aaab2a411c5a62979'
GLOBAL_BASELINE = {
    'global-A': {'audit': 37, 'images': 71, 'originals_available': 51,
                 'images_with_ocr_hints': 0, 'images_matched': 21, 'conditions_confirmed': 0},
    'global-B': {'audit': 38, 'images': 71, 'originals_available': 51,
                 'images_with_ocr_hints': 0, 'images_matched': 26, 'conditions_confirmed': 0},
}
MVP_OFFICIAL = {
    'I16': ('https://riamediabank.ru/media/9358724.html', '9358724', 'Алексей Никольский', 'paid_license_required'),
    'I17': ('https://riamediabank.ru/media/9337210.html', '9337210', 'Алексей Филиппов', 'paid_license_required'),
    'I33': ('https://lori.ru/1608469', '1608469', 'Михаил Марковский', None),
    'I34': ('https://lori.ru/4770997', '4770997', 'Игорь Литвяк', 'editorial_only'),
    'I35': ('https://lori.ru/37554510', '37554510', 'Андрей Степанов', None),
    'I36': ('https://lori.ru/38202362', '38202362', 'E. O.', 'editorial_only'),
    'I18': ('https://stock.adobe.com/2037688655', '2037688655', 'The Picture Pantry', 'paid_license_required'),
    'I19': ('https://stock.adobe.com/2037679212', '2037679212', 'The Picture Pantry', 'paid_license_required'),
}
MVP_ORDER = ('I16', 'I17', 'I33', 'I34', 'I35', 'I36', 'I15', 'I18', 'I19', 'I31', 'I32',
             'I39', 'I40', 'I41', 'I46', 'I64', 'I68')


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=True, indent=2) + '\n', encoding='utf-8')


def create_controls(directory):
    from pptx import Presentation
    from pptx.util import Inches

    exact = Presentation()
    reduced = Presentation()
    references = Presentation()
    reference_slide = references.slides.add_slide(references.slide_layouts[6])
    sources = reference_slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(9), Inches(5)).text_frame
    manifest = []
    for index, (filename, kind, author, expected_hash) in enumerate(CONTROLS, 1):
        info, material = commons.card(commons._file_url('File:' + filename), monotonic() + 18, fetch)
        data = fetch(material['media_url'], monotonic() + 25, 10_000_000).data
        digest = sha256(data).hexdigest()
        if digest != expected_hash or sha1(data).hexdigest() != info.get('sha1'):
            raise ValueError(f'Commons checksum mismatch for {filename}')
        if material['license'].get('kind') != kind or material['author'] != author:
            raise ValueError(f'Commons metadata changed for {filename}')
        original = directory / f'0{index}-{filename}'
        original.write_bytes(data)
        with Image.open(BytesIO(data)) as picture:
            if picture.format != 'JPEG':
                raise ValueError(f'Expected a JPEG for {filename}')
            variant = normalized(picture).convert('RGB')
            variant.thumbnail((510, 510), Image.Resampling.LANCZOS)
            buffer = BytesIO()
            variant.save(buffer, 'JPEG', quality=62)
        recompressed = buffer.getvalue()
        variant_hash = sha256(recompressed).hexdigest()
        if variant_hash == digest or len(recompressed) >= len(data):
            raise ValueError(f'Recompressed fixture did not reduce {filename}')
        for deck, payload in ((exact, data), (reduced, recompressed)):
            slide = deck.slides.add_slide(deck.slide_layouts[6])
            slide.shapes.add_picture(BytesIO(payload), Inches(1), Inches(1), width=Inches(7.5))
        paragraph = sources.add_paragraph()
        link = paragraph.add_run()
        link.text = filename
        link.hyperlink.address = material['url']
        manifest.append({'file': original.name, 'source': material['url'], 'original_url': material['media_url'],
                         'license': kind, 'license_url': material['license']['url'], 'author': author,
                         'sha1': info['sha1'], 'sha256': digest, 'recompressed_sha256': variant_hash})
    decks = (('originals.pptx', exact, 'sha256'), ('recompressed.pptx', reduced, 'recompressed_sha256'))
    for filename, deck, hash_field in decks:
        path = directory / filename
        deck.save(path)
        with ZipFile(path) as archive:
            media_hashes = [sha256(archive.read(f'ppt/media/image{i}.jpg')).hexdigest()
                            for i in range(1, len(manifest) + 1)]
        if media_hashes != [row[hash_field] for row in manifest]:
            raise ValueError(f'Unexpected image bytes in {filename}')
    references.save(directory / 'sources.pptx')
    write_json(directory / 'expected.json', manifest)
    return manifest


@contextmanager
def local_server(database):
    # This command runs in its own process and uses a disposable database.
    settings.database_path = str(database)
    settings.ai_provider = 'off'
    os.environ['AI_PROVIDER'] = 'off'
    server = uvicorn.Server(uvicorn.Config('app.main:app', host='127.0.0.1', port=0, loop='asyncio',
                                           proxy_headers=False, access_log=False, log_level='warning'))
    thread = Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = monotonic() + 15
        while not server.started:
            if not thread.is_alive() or monotonic() >= deadline:
                raise RuntimeError('Could not start the local TraceMuse server')
            sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        timeout = httpx.Timeout(14_400, connect=10)
        with httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False, timeout=timeout) as client:
            client.get('/api/health').raise_for_status()
            yield client
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def upload(client, files, *, reference=None, reverse=False):
    data = {'online_search': 'true', 'reverse_search': str(reverse).lower(),
            'ai_analysis': 'false', 'use_cache': 'false', 'intended_use': 'commercial'}
    with ExitStack() as streams:
        parts = [('files', (file.name, streams.enter_context(file.open('rb')))) for file in files]
        if reference:
            parts.append(('reference', (reference.name, streams.enter_context(reference.open('rb')))))
        response = client.post('/api/audits', files=parts, data=data)
    response.raise_for_status()
    payload = response.json()
    if payload.get('errors') or len(payload.get('items', [])) != len(files):
        raise ValueError(f"Audit upload returned {len(payload.get('items', []))} items for {len(files)} files")
    return payload


def pdf_links(data):
    pages = PdfReader(BytesIO(data)).pages
    links = set()
    for page in pages:
        for annotation in page.get('/Annots', []):
            if uri := annotation.get_object().get('/A', {}).get('/URI'):
                links.add(source_key(uri))
    if not len(pages):
        raise ValueError('PDF contained no pages')
    return links


def peak_rss_bytes():
    if os.name != 'nt':
        import resource
        from sys import platform

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if platform == 'darwin' else 1024)
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('page_faults', wintypes.DWORD),
                    ('peak_working_set', ctypes.c_size_t), ('remaining', ctypes.c_size_t * 7)]

    counters = Counters()
    counters.size = ctypes.sizeof(counters)
    handle = ctypes.windll.kernel32.GetCurrentProcess
    handle.restype = wintypes.HANDLE
    read = ctypes.windll.psapi.GetProcessMemoryInfo
    read.argtypes = (wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD)
    return counters.peak_working_set if read(handle(), ctypes.byref(counters), counters.size) else None


def run_case(client, directory, label, files, manifest=None, *, reference=None, reverse=False, hash_field='sha256'):
    started = monotonic()
    result = {'status': 'FAIL', 'audits': [], 'pdfs': [], 'seconds': 0,
              'confirmed': 0, 'expected': len(manifest) if manifest is not None else None}
    expected = {row[hash_field]: row for row in manifest or []}
    seen = set()
    try:
        payload = upload(client, files, reference=reference, reverse=reverse)
        passed = True
        pdf_passed = True
        batch_links = set()
        for index, audit in enumerate(payload['items'], 1):
            endpoint = f"/api/audits/{audit['id']}"
            public = client.get(endpoint).raise_for_status().json()
            raw = client.get(endpoint + '/report.json').raise_for_status().json()
            detail = _audit_summary(raw)
            options = detail['options']
            passed &= options.get('ai_analysis') is False and options.get('use_cache') is False
            passed &= options.get('online_search') is True and bool(options.get('reverse_search')) == reverse
            cards = {card.get('id'): card for card in public['result']['image_review']['cards']}
            sources = set()
            for image in raw['result']['image_review']['items']:
                source = image.get('source') or {}
                card = cards.get(image['id'], {})
                if url := card.get('source_url'):
                    sources.add(source_key(url))
                if terms := card.get('license_url'):
                    sources.add(source_key(terms))
                for field in ('candidate_url', 'media_url', 'agreement_url'):
                    if address := card.get(field):
                        sources.add(source_key(address))
                if manifest is None:
                    result['confirmed'] += bool(source.get('license', {}).get('kind') and url)
                    continue
                digest = image['diagnostics']['sha256']
                wanted = expected.get(digest)
                if not wanted or digest in seen:
                    passed = False
                    continue
                seen.add(digest)
                licence = (source.get('license') or {}).get('kind')
                if (licence == wanted['license'] and source.get('author') == wanted['author']
                    and url and source_key(url) == source_key(wanted['source'])
                    and (licence == 'cc0' or wanted['author'] in card.get('credit', ''))):
                    result['confirmed'] += 1
            result['audits'].append(detail)
            if reverse and manifest is None:
                diagnostics_name = f'{label}-{index}-report.json' if len(files) > 1 else f'{label}-report.json'
                write_json(directory / diagnostics_name, raw)
            data = client.get(endpoint + '/report.pdf').raise_for_status().content
            filename = f'{label}-{index}.pdf' if len(files) > 1 else f'{label}.pdf'
            (directory / filename).write_bytes(data)
            pdf_passed &= pdf_links(data) == sources
            result['pdfs'].append(filename)
            batch_links.update(sources)
        if batch_id := payload.get('batch_id'):
            data = client.get(f'/api/batches/{batch_id}/report.pdf').raise_for_status().content
            (directory / f'{label}-batch.pdf').write_bytes(data)
            pdf_passed &= pdf_links(data) == batch_links
            result['pdfs'].append(f'{label}-batch.pdf')
        result['pdf_status'] = 'PASS' if pdf_passed else 'FAIL'
        if manifest is None:
            result['status'] = 'DIAGNOSTIC' if passed and pdf_passed else 'FAIL'
        elif passed and seen == expected.keys() and result['confirmed'] == len(expected) and pdf_passed:
            result['status'] = 'PASS'
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
        result['error'] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
    result['seconds'] = round(monotonic() - started, 1)
    result['peak_process_rss_bytes'] = peak_rss_bytes()
    return result


def run_mvp(client, directory, archive_path, stages, selected):
    with ZipFile(archive_path) as archive, TemporaryDirectory(prefix='tracemuse-controls-') as folder:
        controls = {}
        for entry in archive.infolist():
            if not (match := re.fullmatch(r'(?:[^/]+/)*blind/(I\d+)(?:[-_ ][^/]*)?\.(jpe?g|png|webp|gif|tiff?)',
                                          entry.filename, re.I)):
                continue
            identifier = match[1].upper()
            if identifier not in selected:
                continue
            if identifier in controls or entry.file_size > settings.max_upload_mb * 1024 * 1024:
                raise ValueError(f'Duplicate or over-limit control: {identifier}')
            path = Path(folder) / f'control.{match[2].lower()}'
            # Keeping I16/I17 out of the production filename removes a possible hint.
            case_dir = Path(folder) / identifier
            case_dir.mkdir()
            target = case_dir / path.name
            target.write_bytes(archive.read(entry))
            controls[identifier] = target

        def record(identifier, audit_id, phase):
            endpoint = f'/api/audits/{audit_id}'
            raw = client.get(endpoint + '/report.json').raise_for_status().json()
            public = client.get(endpoint).raise_for_status().json()
            image, = raw['result']['image_review']['items']
            card, = public['result']['image_review']['cards']
            (directory / f'{identifier}-{phase}.pdf').write_bytes(client.get(endpoint + '/report.pdf').raise_for_status().content)
            source = image.get('source') or {}
            found = source.get('asset_id') or card.get('asset_id')
            kind = (source.get('license') or {}).get('kind')
            expected = MVP_OFFICIAL.get(identifier)
            verdict = 'DIAGNOSTIC'
            if expected and (identifier != 'I19' or phase == 'provided'):
                url, asset_id, author, licence = expected
                if (found == asset_id and kind and (not licence or kind == licence) and source.get('url')
                        and source_key(url) == source_key(source['url'])
                        and ' '.join((source.get('author') or '').split()).casefold() == author.casefold()):
                    verdict = 'PASS'
                elif found == asset_id and not kind and card['status'] in {'metadata_hint', 'matched_unknown'}:
                    verdict = 'PARTIAL'
                else:
                    verdict = 'FAIL'
            stages[f'{identifier}-{phase}'] = {'status': verdict, 'asset_id': found, 'license': kind,
                                             'author': source.get('author'), 'card_status': card['status'],
                                             'review': _audit_summary(raw)}
            print(f'{verdict} {identifier}-{phase} {found or ""}', flush=True)
            return image['id']

        def check(identifier):
            if identifier not in controls:
                stages[f'{identifier}-blind'] = {'status': 'SKIP', 'reason': 'Control file absent'}
                return
            item, = upload(client, [controls[identifier]], reverse=True)['items']
            audit_id = item['id']
            image_id = record(identifier, audit_id, 'blind')
            if identifier in {'I33', 'I34', 'I35', 'I36', 'I19'}:
                client.post(f'/api/audits/{audit_id}/images/{image_id}/source',
                            json={'reference_url': MVP_OFFICIAL[identifier][0]}).raise_for_status()
                record(identifier, audit_id, 'provided')
        if not controls:
            raise ValueError('No I-numbered image files found under blind/ in the control archive')
        for identifier in ('I16', 'I17'):
            if identifier in selected:
                check(identifier)
                write_json(directory / 'diagnostics.json', {'stages': stages})
        with ThreadPoolExecutor(max_workers=3) as pool:
            for _ in pool.map(check, [identifier for identifier in selected if identifier not in {'I16', 'I17'}]):
                write_json(directory / 'diagnostics.json', {'stages': stages.copy()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=BACKEND_DIR.parent / 'test-artifacts' / 'control')
    parser.add_argument('--presentation', type=Path, action='append', default=[])
    parser.add_argument('--blind', type=Path)
    parser.add_argument('--reference', type=Path)
    parser.add_argument('--global-only', action='store_true')
    parser.add_argument('--mvp-controls', type=Path)
    parser.add_argument('--mvp-images', nargs='+', choices=MVP_ORDER)
    args = parser.parse_args()
    if bool(args.blind) != bool(args.reference) or (args.global_only and not args.blind):
        parser.error('--blind and --reference are required together for global A/B')
    args.output.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(prefix='run-', dir=args.output.resolve()))
    print(directory, flush=True)
    report = {'stages': {}}
    stages = report['stages']
    try:
        controls = []
        if not args.global_only and not args.mvp_controls:
            try:
                controls = create_controls(directory)
                stages['fixtures'] = {'status': 'PASS', 'total': len(controls)}
                print('PASS fixtures', flush=True)
            except (httpx.HTTPError, ImportError, OSError, ValueError, TypeError) as exc:
                stages['fixtures'] = {'status': 'FAIL', 'error': str(exc)}
                print(f'FAIL fixtures: {exc}', flush=True)
        with TemporaryDirectory(prefix='tracemuse-acceptance-') as temporary, local_server(Path(temporary) / 'test.sqlite3') as client:
            report['build'] = client.get('/api/health').raise_for_status().json().get('build')
            if args.mvp_controls:
                run_mvp(client, directory, args.mvp_controls, stages, args.mvp_images or MVP_ORDER)
            cases = [
                ('A-jpg', [directory / row['file'] for row in controls], {}, 'sha256'),
                ('B-originals', [directory / 'originals.pptx'], {}, 'sha256'),
                ('C-with-sources', [directory / 'recompressed.pptx'], {'reference': directory / 'sources.pptx'},
                 'recompressed_sha256'),
                ('D-blind', [directory / 'recompressed.pptx'], {'reverse': True}, 'recompressed_sha256'),
            ]
            for label, files, options, field in cases if controls else []:
                result = run_case(client, directory, label, files, controls, hash_field=field, **options)
                stages[label] = result
                print(f"{result['status']} {label} {result['confirmed']}/{result['expected']}", flush=True)
            if args.blind:
                with args.blind.open('rb') as file:
                    from hashlib import file_digest

                    digest = file_digest(file, 'sha256').hexdigest()
                for label, reference in (('global-A', None), ('global-B', args.reference)):
                    result = run_case(client, directory, label, [args.blind], reference=reference, reverse=True)
                    stages[label] = result | {'baseline_input_sha256_matches': digest == GLOBAL_SHA256}
                    if digest == GLOBAL_SHA256 and result['audits']:
                        baseline = GLOBAL_BASELINE[label]
                        metrics = result['audits'][0]['metrics']
                        stages[label]['baseline'] = baseline
                        stages[label]['delta'] = {key: metrics[key] - value for key, value in baseline.items() if key in metrics}
                    print(f"{result['status']} {label} {result['confirmed']}", flush=True)
                    write_json(directory / 'diagnostics.json', report)
            for index, file in enumerate(args.presentation, 1):
                label = f'user-{index}'
                result = run_case(client, directory, label, [file], reverse=True)
                stages[label] = result | {'file': file.name}
                print(f"{result['status']} {label} {result['confirmed']}", flush=True)
            if controls:
                stages['E-pdf'] = {'status': 'PASS' if all(stages[label].get('pdf_status') == 'PASS'
                                                            for label, *_ in cases) else 'FAIL'}
                print(f"{stages['E-pdf']['status']} E-pdf", flush=True)
    except (ImportError, OSError, ValueError, TypeError, RuntimeError, KeyError, httpx.HTTPError, BadZipFile) as exc:
        stage = 'server' if 'fixtures' in stages else 'fixtures'
        stages[stage] = {'status': 'FAIL', 'error': str(exc)}
        print(f'FAIL {stage}: {exc}', flush=True)
    finally:
        write_json(directory / 'diagnostics.json', report)
    return 1 if any(stage['status'] == 'FAIL' for stage in stages.values()) else 0


if __name__ == '__main__':
    raise SystemExit(main())
