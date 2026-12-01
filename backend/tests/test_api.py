import hashlib
import json
import sqlite3
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from urllib.parse import urlencode
from zipfile import ZipFile
from uuid import uuid4

import pytest
import httpx
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader

from app.config import settings
from app import deepseek, rights, web_images
from app.main import app
from app.audits import assessment, upload_directory
from app.public_web import PublicResponse
from app.reverse_search import SearchResult


HTML = '<!doctype html><title>Курсовая</title><p>Проверка перед публикацией</p>' \
       '<a href="https://example.org/material">Ссылка источника</a>'.encode('utf-8')


@pytest.fixture
def isolated_data(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'database_path', str(tmp_path / 'testing.sqlite3'))
    monkeypatch.setattr(settings, 'legal_snapshot_path', '')
    monkeypatch.setattr(settings, 'max_upload_mb', 1)
    return tmp_path


def client():
    return TestClient(app, base_url='http://127.0.0.1')


def upload(session, content=HTML, filename='Курсовая.html'):
    return session.post('/api/audits', files=[('files', (filename, content, 'text/html'))])


@pytest.mark.parametrize(('card_url', 'media_url', 'terms', 'expected'), [
    ('https://www.istockphoto.com/vector/fixture-gm1234567-123456',
     'https://media.istockphoto.com/id/1234567/vector/fixture.jpg',
     'https://www.istockphoto.com/legal/license-agreement', 'paid_license_required'),
    ('https://riamediabank.ru/media/1234567.html',
     'https://img.riamediabank.ru/images/vol1%2Fmedia%2Foriginal%2F0000%2F0123%2F45%2F000001234567_preview.jpg',
     'https://riamediabank.ru/docs/about/license.html', 'paid_license_required'),
    ('https://www.gettyimages.com/detail/news-photo/fixture/1234567',
     'https://media.gettyimages.com/id/1234567/photo/fixture.jpg',
     'https://www.gettyimages.com/eula', 'editorial_only'),
])
def test_stock_license_survives_persistence_and_report(isolated_data, monkeypatch, card_url, media_url, terms, expected):
    image = BytesIO()
    Image.new('RGB', (180, 120), 'orange').save(image, 'JPEG')
    body = (f'<meta property="og:image" content="{media_url}"><meta name="author" content="Fixture Artist">').encode()
    pages = {card_url: PublicResponse(card_url, 'text/html', body),
             media_url: PublicResponse(media_url, 'image/jpeg', image.getvalue())}
    monkeypatch.setattr(web_images, 'fetch', lambda url, *_: pages[url])

    with client() as session:
        audit_id = upload(session, image.getvalue(), 'photo.jpg').json()['items'][0]['id']
        url = f'/api/audits/{audit_id}'
        response = session.post(url + '/images/I1/retry', json={'reference_url': card_url, 'use_cache': False})
        assert response.is_success, response.text
        detail = session.get(url + '/report.json').json()['result']['image_review']['items'][0]
        assert detail['rights']['category'] == expected
        assert detail['source']['asset_id'] == '1234567'
        assert detail['source']['match_kind'] == 'bytes'
        assert detail['source']['author'] == 'Fixture Artist'
        assert 'commercial_allowed' not in detail['source']['license'] or not detail['source']['license']['commercial_allowed']
        public = session.get(url).json()['result']['image_review']['cards'][0]
        assert public['source_url'] == card_url and public['license_url'] == terms
        pdf = PdfReader(BytesIO(session.get(url + '/report.pdf').content))
        assert 'Fixture Artist' in pdf.pages[0].extract_text()
        links = [annot.get_object().get('/A', {}).get('/URI') for annot in pdf.pages[0].get('/Annots', [])]
        assert {card_url, terms}.issubset(links)


def test_upload_report_reopen_rerun_and_delete(isolated_data):
    with client() as session:
        assert session.get('/api/health').json()['max_upload_mb'] == 1
        response = session.post('/api/audits', files=[
            ('files', ('Курсовая.html', HTML, 'text/html')),
            ('files', ('source.html', HTML, 'text/html')),
            ('files', ('empty.svg', b'', 'image/svg+xml')),
        ])
        assert response.status_code == 201, response.text
        result = response.json()
        first, second = result['items']
        assert first['sha256'] == second['sha256'] == hashlib.sha256(HTML).hexdigest()
        assert first['size_bytes'] == len(HTML)
        assert result['errors'][0]['filename'] == 'empty.svg'
        assert len(list(upload_directory().glob('*.bin'))) == 2
        audit_url = f"/api/audits/{first['id']}"
        detail = session.get(audit_url).json()
        data = detail['result']
        assert data['extraction']['format'] == 'HTML'
        assert 'Проверка перед публикацией' in data['extraction']['text']
        assert 'https://example.org/material' in data['extraction']['links']
        assert data['options'] == {'online_search': False, 'ai_analysis': False, 'intended_use': 'unspecified'}
        assert data['sources']['status'] == 'local_only'
        assert data['legal']['status'] == 'manual_review'
        json_report = session.get(audit_url + '/report.json')
        assert json_report.json()['result']['extraction'] == detail['result']['extraction']
        assert json_report.headers['content-disposition'].startswith('attachment;')
        pdf_report = session.get(audit_url + '/report.pdf')
        assert pdf_report.headers['content-type'] == 'application/pdf'
        reader = PdfReader(BytesIO(pdf_report.content))
        assert any('Курсовая' in page.extract_text() and '.html' not in page.extract_text() for page in reader.pages)
        batch_id = result['batch_id']
        batch = session.get(f'/api/batches/{batch_id}').json()
        assert [item['id'] for item in batch['items']] == [first['id'], second['id']]
        pdf = PdfReader(BytesIO(session.get(f'/api/batches/{batch_id}/report.pdf').content))
        text = ''.join(page.extract_text() for page in pdf.pages)
        assert text.index('Курсовая') < text.index('source')
        assert text.count('Trace') == 1
    with client() as session:
        assert session.get(f'/api/batches/{batch_id}').json()['errors'] == result['errors']
        assert [entry['id'] for entry in session.get('/api/audits').json()['items']] == [second['id'], first['id']]
        rerun = session.post(audit_url + '/rerun', json={})
        assert rerun.status_code == 201, rerun.text
        assert rerun.json()['id'] not in {first['id'], second['id']}
        assert rerun.json()['sha256'] == first['sha256']
        assert session.delete(audit_url).status_code == 204
        assert session.get(audit_url).status_code == 404
        assert session.get(audit_url + '/report.json').status_code == 404
        assert len(list(upload_directory().glob('*.bin'))) == 2


def test_input_errors_and_local_origin_guard(isolated_data):
    with client() as session:
        empty = upload(session, b'')
        assert empty.status_code == 422
        assert empty.json()['errors'][0]['message']
        large = upload(session, b'a' * (1024 * 1024 + 1))
        assert large.status_code == 413
        absent = session.post('/api/audits', json={})
        assert absent.status_code == 415
        no_consent = session.post('/api/audits', files={'files': ('one.html', HTML)}, data={'online_search': 'maybe'})
        assert no_consent.status_code == 400
        denied = session.post('/api/audits', files={'files': ('one.html', HTML)}, headers={'Origin': 'https://example.org'})
        assert denied.status_code == 403
        assert session.get('/api/audits').json() == {'items': []}


def test_progress_reports_actual_active_stage_and_survives_new_request(isolated_data, monkeypatch):
    active, release = Event(), Event()
    photo = BytesIO()
    Image.new('RGB', (150, 120), 'blue').save(photo, 'JPEG')

    def query(*_args):
        active.set()
        assert release.wait(12)
        return {}

    monkeypatch.setattr(rights, '_query', query)
    monkeypatch.setattr('app.audits.search_sources', lambda *_, **__: {'status': 'complete', 'items': []})
    identity = str(uuid4())
    with client() as session, ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(session.post, '/api/audits', files={'files': ('fixture.jpg', photo.getvalue())},
                                 data={'online_search': 'true', 'reverse_search': 'false'},
                                 headers={'X-TraceMuse-Progress': identity})
        try:
            assert active.wait(7)
            poll = session.get('/api/audit-progress/' + identity)
            assert poll.status_code == 200 and poll.headers['cache-control'] == 'no-store'
            snapshot = poll.json()
            assert snapshot['active'] == ['commons'] and snapshot['detected'] == 1 and snapshot['completed'] == 0
        finally:
            release.set()
        posted = result.result(timeout=12)
        assert posted.status_code == 201
        recovered = session.get('/api/audit-progress/' + identity).json()
        assert recovered['status'] == 'done' and recovered['result'] == posted.json()
        assert recovered['completed'] == 0 and recovered['incomplete'] == recovered['unconfirmed'] == 1
        assert recovered['active'] == []


def test_source_presentation_verifies_link_without_granting_permission(isolated_data, monkeypatch):
    primary = BytesIO()
    Image.new('RGB', (200, 150), 'blue').save(primary, format='JPEG')
    media = 'https://publisher.example.org/image.jpg'
    nested = 'https://ya.ru/images/search?' + urlencode({'img_url': media})
    unsafe = 'https://ya.ru/images/search?' + urlencode({'img_url': 'https://127.0.0.1/example.jpg'})
    reference = BytesIO()
    with ZipFile(reference, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types><Override PartName="/ppt/presentation.xml" '
                         'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/></Types>')
        archive.writestr('ppt/presentation.xml', '<presentation/>')
        archive.writestr('ppt/slides/slide1.xml', f'<sld><p><t>{nested}</t></p><p><t>{unsafe}</t></p></sld>')

    def fetch(url, _deadline, _limit):
        assert url == media
        return PublicResponse(url, 'image/jpeg', primary.getvalue())

    monkeypatch.setattr(web_images, 'fetch', fetch)
    monkeypatch.setattr(rights, '_query', lambda *_: {})
    monkeypatch.setattr('app.audits.search_sources', lambda *_args, **_kwargs: {'status': 'complete', 'items': []})
    files = [('files', ('photo.jpg', primary.getvalue())), ('reference', ('sources.pptx', reference.getvalue()))]
    with client() as session:
        assert session.post('/api/audits', files=files).status_code == 400
        response = session.post('/api/audits', files=files, data={'online_search': 'true', 'reverse_search': 'false'})
        assert response.status_code == 201, response.text
        audit_id = response.json()['items'][0]['id']
        audit_url = f'/api/audits/{audit_id}'
        review = session.get(audit_url + '/report.json').json()['result']['image_review']
        assert review['linked_check'].pop('seconds') >= 0
        assert review['linked_check'] == {'reference': 'sources.pptx', 'checked': 1, 'eligible': 1, 'matched': 1,
                                          'received': 2, 'processed': 1, 'pending': 0, 'skipped': 1,
                                          'skip_reasons': {'unsupported_url': 1},
                                          'pages': [{'url': media, 'status': 'matched', 'reason': '', 'media_checked': 1,
                                                     'matched_images': ['I1']}]}
        assert not review['items'][0]['reverse_attempts']
        item, = review['items']
        assert item['web_matches'][0]['url'] == media
        assert item['rights']['action'] == 'unverified'
        assert len(list(upload_directory().glob('*.bin'))) == 1
        pdf = PdfReader(BytesIO(session.get(audit_url + '/report.pdf').content))
        text = ''.join(page.extract_text() for page in pdf.pages)
        assert 'Изображение найдено. Условия не подтверждены.' in text
        assert 'reference' not in text


def test_pdf_distinguishes_new_partial_states_and_older_audits():
    from app.image_report import image_cards
    from app.report import render_pdf

    source = 'https://lori.ru/1608469'
    copy = 'https://publisher.example.org/exact.jpg'
    items = [
        {'id': 'I1', 'web_matches': [{'url': copy, 'match_kind': 'bytes', 'source_type': 'direct_media',
                                     'source_leads': [source], 'author_hint': 'Пример автора'}]},
        {'id': 'I2', 'diagnostics': {'metadata': {'hints': {'source_leads': [source], 'asset_id_hint': '1608469'}}}},
        {'id': 'I3', 'search_status': 'partial'}, {'id': 'I4'},
    ]
    review = {'items': items}
    cards = image_cards(review)
    assert [card['status'] for card in cards] == ['matched_unknown', 'metadata_hint', 'partial', 'not_found']
    assert all('author' not in card and 'license' not in card for card in cards)
    pdf = PdfReader(BytesIO(render_pdf({'filename': 'Test.pptx', 'result': {'image_review': review}})))
    text = ' '.join(page.extract_text() for page in pdf.pages)
    for label in ('Изображение найдено. Условия не подтверждены.', 'Найдены сведения для проверки.',
                  'Поиск выполнен частично.', 'Источник лицензии: Не найден.'):
        assert label in text
    urls = {annotation.get_object().get('/A', {}).get('/URI')
            for page in pdf.pages for annotation in page.get('/Annots', [])}
    assert {source, copy} <= urls


def test_card_prefers_a_repeated_ocr_identifier_to_a_conflicting_filename():
    from app.image_report import image_cards

    review = {'items': [{'search_status': 'partial', 'diagnostics': {
        'queue': [{'url': 'https://lori.ru/1234567', 'origins': ['indexed_filename']}],
        'ocr': {'extended': {'hints': [{'kind': 'asset_id', 'id': '7654321', 'provider': 'Лори', 'support': 2}]}},
    }}]}
    card, = image_cards(review)
    assert card['status'] == 'metadata_hint' and card['asset_id'] == '7654321'
    assert 'license' not in card


def test_online_upload_runs_reverse_search_by_default(isolated_data, monkeypatch):
    data = BytesIO()
    Image.new('RGB', (120, 100), 'blue').save(data, format='JPEG')
    monkeypatch.setattr(rights, 'search_previews', lambda images, *, provider: {
        sha: SearchResult('no_results', [], [{'provider': provider, 'status': 'no_results'}], provider) for sha in images
    })
    monkeypatch.setattr(rights, '_query', lambda *_: {})
    monkeypatch.setattr('app.audits.search_sources', lambda *_args, **_kwargs: {'status': 'complete', 'items': []})
    with client() as session:
        response = session.post('/api/audits', files={'files': ('photo.jpg', data.getvalue())}, data={'online_search': 'true'})
        assert response.status_code == 201, response.text
        audit_id = response.json()['items'][0]['id']
        result = session.get(f'/api/audits/{audit_id}/report.json').json()['result']
        assert result['options']['reverse_search'] is True
        attempts = result['image_review']['items'][0]['reverse_attempts']
        assert all(attempt['seconds'] >= 0 for attempt in attempts)
        assert [{key: attempt[key] for key in ('provider', 'status')} for attempt in attempts] == [
            {'provider': 'Яндекс', 'status': 'no_results'}, {'provider': 'Google Lens', 'status': 'no_results'},
        ]


def test_original_database_migration(isolated_data):
    with sqlite3.connect(settings.database_path) as conn:
        conn.execute('''CREATE TABLE audits (id INTEGER PRIMARY KEY, project_id INTEGER, filename TEXT NOT NULL,
                        status TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, result_json TEXT)''')
        conn.execute("INSERT INTO audits (filename, status) VALUES ('старый.html', 'created')")
    with client() as session:
        detail = session.get('/api/audits/1').json()
        assert detail['filename'] == 'старый.html'
        assert detail['result']['extraction']['warnings']
        assert session.post('/api/audits/1/rerun', json={}).status_code == 422
        assert upload(session).status_code == 201


def test_secret_validation_does_not_echo_input(isolated_data):
    with client() as session:
        invalid = 'fake-secret-value-' * 40
        response = session.put('/api/settings/deepseek', json={'api_key': invalid})
        assert response.status_code == 422
        assert invalid not in response.text



def test_provider_settings_keys_generation_and_active_switch(isolated_data, monkeypatch):
    calls = []

    def provider(request):
        calls.append(request.url.path)
        assert request.headers['authorization'] == 'Bearer sk-unit-custom'
        content = json.loads(request.content)
        assert content['model'] == 'test-model'
        answer = '{"trace_muse":true}' if len(calls) == 1 else '{"observations":[]}'
        return httpx.Response(200, json={'choices': [{'message': {'content': answer}}]})

    def mock_client(provider_id, config):
        assert provider_id == 'custom'
        assert config['base_url'] == 'https://api.example.org/v1'
        return httpx.Client(base_url=config['base_url'], transport=httpx.MockTransport(provider))

    monkeypatch.setattr(deepseek, '_client', mock_client)
    with client() as session:
        settings_url = '/api/settings/'
        for name, key in [('openai', 'sk-unit-openai'), ('custom', 'sk-unit-custom')]:
            data = {'api_key': key}
            if name == 'custom':
                data.update(model='test-model', base_url='https://api.example.org/v1')
            saved = session.put(settings_url + name, json=data)
            assert saved.status_code == 200
            assert key not in saved.text
        assert session.put(settings_url + 'active', json={'provider': 'custom'}).json()['ai']['provider'] == 'custom'
        assert session.post(settings_url + 'custom/test').json()['status'] == 'ok'
        response = session.post('/api/audits', files={'files': ('sample.html', HTML)}, data={'ai_analysis': 'true'})
        assert response.status_code == 201
        audit_id = response.json()['items'][0]['id']
        result = session.get(f'/api/audits/{audit_id}').json()['result']['ai']
        assert result['provider'] == 'custom' and result['status'] == 'ok'
        assert calls == ['/v1/chat/completions', '/v1/chat/completions']
        assert 'sk-unit' not in session.get(settings_url.rstrip('/')).text
        assert session.put(settings_url + 'active', json={'provider': 'off'}).json()['ai'] is None
        removed = session.put(settings_url + 'openai', json={'api_key': ''}).json()
        keys = {setting['provider']: setting['has_key'] for setting in removed['providers']}
        assert keys['custom'] and not keys['openai']


def test_recovery_after_interrupted_storage_change(isolated_data):
    with client() as session:
        item = upload(session).json()['items'][0]
    directory = upload_directory()
    original = next(directory.glob('*.bin'))
    trash = original.with_suffix('.deleted')
    orphan = directory / '00000000000040008000000000000000.bin'
    original.replace(trash)
    orphan.write_bytes(HTML)
    with client() as session:
        assert original.exists()
        assert not trash.exists()
        assert not orphan.exists()
        assert session.get(f"/api/audits/{item['id']}").status_code == 200


def test_rating_uses_intended_use_only_for_exact_evidence():
    extracted = {'format': 'JPEG', 'images': [{}]}
    license_terms = {'commercial_allowed': False, 'derivatives_distribution_allowed': True}
    weak = {'items': [{'method': 'visual_similarity', 'license': license_terms}]}
    exact = {'items': [{'method': 'identical_image', 'license': license_terms}]}
    assert assessment(extracted, weak, {}, 'commercial')['level'] == 'insufficient_data'
    assert assessment(extracted, exact, {}, 'commercial')['level'] == 'high'
    assert assessment(extracted, exact, {}, 'unspecified')['level'] == 'manual_review'
    license_terms.update(commercial_allowed=True, attribution_required=True)
    assert assessment(extracted, exact, {}, 'commercial')['level'] == 'medium'
    license_terms.update(attribution_required=False)
    assert assessment(extracted, exact, {}, 'commercial')['level'] == 'low'


def test_ai_401_keeps_verified_licence_in_full_audit(isolated_data, monkeypatch):
    from test_rights import image_info

    image = BytesIO()
    Image.new('RGB', (120, 100), 'pink').save(image, 'JPEG')
    content = image.getvalue()
    digest = hashlib.sha1(content).hexdigest()
    monkeypatch.setattr(rights, '_query', lambda *_: {'allimages': [image_info('Licensed.jpg', sha1=digest)]})
    monkeypatch.setattr('app.audits.search_sources', lambda *_, **__: {'status': 'complete', 'items': []})
    def reject(*_, **__):
        raise deepseek.ProviderError('HTTP 401. Ключ отклонён.', 401)
    monkeypatch.setattr(deepseek, '_request', reject)
    with client() as session:
        session.put('/api/settings/deepseek', json={'api_key': 'fixture-pseudo-key'})
        response = session.post('/api/audits', files={'files': ('photo.jpg', content)},
                                data={'online_search': 'true', 'ai_analysis': 'true', 'use_cache': 'false'})
        assert response.status_code == 201
        audit = session.get(f"/api/audits/{response.json()['items'][0]['id']}").json()['result']
        assert audit['ai']['status'] == 'error'
        assert audit['image_review']['cards'][0]['license'] == 'CC BY 4.0'


def test_retry_a_single_image_keeps_other_proofs_and_updates_existing_pdf(isolated_data, monkeypatch):
    from test_rights import image_info

    images = []
    for color in ('pink', 'green'):
        photo = BytesIO()
        Image.new('RGB', (120, 100), color).save(photo, 'JPEG')
        images.append(photo.getvalue())
    archive = BytesIO()
    with ZipFile(archive, 'w') as file:
        for index, photo in enumerate(images):
            file.writestr(f'{index}.jpg', photo)
    approved = {hashlib.sha1(images[0]).hexdigest(): 'First.jpg'}
    checked = []

    def query(_client, _deadline, params):
        if digest := params.get('aisha1'):
            checked.append(digest)
            if digest in approved:
                return {'allimages': [image_info(approved[digest], sha1=digest)]}
        return {}

    monkeypatch.setattr(rights, '_query', query)
    monkeypatch.setattr('app.audits.search_sources', lambda *_, **__: {'status': 'complete', 'items': []})
    with client() as session:
        response = session.post('/api/audits', files={'files': ('images.zip', archive.getvalue())},
                                data={'online_search': 'true', 'reverse_search': 'false'})
        assert response.status_code == 201, response.text
        path = '/api/audits/' + str(response.json()['items'][0]['id'])
        cards = session.get(path).json()['result']['image_review']['cards']
        verified = next(card for card in cards if card.get('source_url'))
        missing = next(card for card in cards if not card.get('source_url'))
        digest = hashlib.sha1(images[1]).hexdigest()
        approved[digest] = 'Second.jpg'
        checked.clear()
        retry = session.post(f'{path}/images/{missing["id"]}/retry', json={'use_cache': False})
        assert retry.status_code == 200, retry.text
        assert checked == [digest]
        updated = retry.json()['result']['image_review']['cards']
        assert verified in updated
        assert any(card.get('source_url', '').endswith('File:Second.jpg') for card in updated)
        pdf = PdfReader(BytesIO(session.get(path + '/report.pdf').content))
        links = [annot.get_object().get('/A', {}).get('/URI') for page in pdf.pages for annot in page.get('/Annots', [])]
        assert {url.rsplit('/', 1)[-1] for url in links if '/wiki/File:' in url} == {'File:First.jpg', 'File:Second.jpg'}
        assert sum('creativecommons.org' in url for url in links) == 2


def test_source_check_uses_only_the_provided_page_and_refreshes_pdf(isolated_data, monkeypatch):
    picture = BytesIO()
    Image.new('RGB', (200, 150), 'blue').save(picture, 'JPEG')
    primary = picture.getvalue()
    link = 'https://unsplash.com/photos/forest-Abcde123456'
    media = 'https://images.unsplash.com/photo-123'
    checked = []
    page = (f'<meta property="og:image" content="{media}">'
            '<p>Free to use under the <a href="/license">Unsplash License</a></p>').encode()

    def fetch(url, *_):
        checked.append(url)
        if url == link:
            return PublicResponse(url, 'text/html', page)
        assert url == media
        return PublicResponse(url, 'image/jpeg', primary)

    def unexpected(*_, **__):
        pytest.fail('single-source verification must not call the automatic search')

    monkeypatch.setattr(web_images, 'fetch', fetch)
    monkeypatch.setattr(rights, '_query', unexpected)
    monkeypatch.setattr(rights, 'search_previews', unexpected)
    monkeypatch.setattr(rights, 'plan_image_searches', unexpected)
    with client() as session:
        created = session.post('/api/audits', files={'files': ('photo.jpg', primary)},
                               data={'intended_use': 'commercial'})
        assert created.status_code == 201
        path = '/api/audits/' + str(created.json()['items'][0]['id'])
        response = session.post(f'{path}/images/I1/source', json={'reference_url': link + '?utm_source=example'})
        assert response.status_code == 200, response.text
        assert checked == [link, media]
        card, = response.json()['result']['image_review']['cards']
        assert card['source_check'] == {'status': 'confirmed', 'url': link}
        assert card['license'] == 'Unsplash License'
        report = PdfReader(BytesIO(session.get(path + '/report.pdf').content))
        assert any('Unsplash License' in page.extract_text() for page in report.pages)


def test_submitted_photo_and_document_are_not_a_verified_licence(isolated_data):
    photo = BytesIO()
    Image.new('RGB', (200, 150), 'blue').save(photo, 'JPEG')
    with client() as session:
        created = session.post('/api/audits', files={'files': ('photo.jpg', photo.getvalue())})
        path = '/api/audits/' + str(created.json()['items'][0]['id'])
        local_pdf = session.get(f'{path}/report.pdf').content
        response = session.post(f'{path}/images/I1/source-evidence',
                                files={'photo': ('photo.jpg', photo.getvalue()), 'document': ('terms.pdf', local_pdf)})
        assert response.status_code == 200, response.text
        card, = response.json()['result']['image_review']['cards']
        assert card['source_evidence'] is True
        assert 'license' not in card


def test_manual_search_download_uses_the_saved_image_even_for_an_offline_audit(isolated_data):
    picture = BytesIO()
    Image.new('RGB', (1050, 720), 'blue').save(picture, 'PNG')
    with client() as session:
        upload = session.post('/api/audits', files={'files': ('photo.png', picture.getvalue())})
        assert upload.status_code == 201
        audit_id = upload.json()['items'][0]['id']
        url = f'/api/audits/{audit_id}/images/I1/search-image'
        response = session.get(url)
        assert response.status_code == 200
        assert response.headers['content-type'] == 'image/jpeg'
        assert response.headers['cache-control'] == 'no-store'
        with Image.open(BytesIO(response.content)) as image:
            assert image.size == (1050, 720)
        assert session.get(url.replace('/I1/', '/I2/')).status_code == 404
