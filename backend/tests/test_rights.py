import hashlib
from io import BytesIO
from zipfile import ZipFile

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr

from app import deepseek, rights
from app.config import settings
from app.extraction import extract
from app.image_report import image_cards
from app.reverse_search import SearchResult

SHA1 = 'a' * 40
SHA256 = 'b' * 64


def image_info(title, sha1=SHA1, license_path='by', declared='CC BY 4.0'):
    return {
        'canonicaltitle': f'File:{title}', 'sha1': sha1, 'mime': 'image/jpeg', 'width': 580, 'height': 400,
        'url': 'https://upload.wikimedia.org/wikipedia/commons/example.jpg',
        'extmetadata': {'LicenseShortName': {'value': declared},
                        'LicenseUrl': {'value': f'https://creativecommons.org/licenses/{license_path}/4.0/'},
                        'Artist': {'value': '<a>Example Author</a>'},
                        'ImageDescription': {'value': 'Ginger domestic cat on a bench'}},
    }


def extraction():
    return {'images': [{'name': 'image1.jpg', 'sha1': SHA1, 'sha256': SHA256, 'width': 580, 'height': 400,
                        'placements': [{'location': 'Слайд 2', 'element': 1}, {'location': 'Слайд 5', 'element': 3}]}]}


def test_exact_source_produces_copy_ready_credit_on_each_slide(monkeypatch):
    monkeypatch.setattr(rights, '_query', lambda *_: {'allimages': [image_info('Original cat.jpg')]})
    item, = rights.review_images(extraction(), 'commercial_modified', True, False)['items']
    assert item['status'] == 'credit'
    assert item['locations'] == ['Слайд 2 · изображение 1', 'Слайд 5 · изображение 3']
    for fragment in ('Example Author', 'https://commons.wikimedia.org/wiki/File:Original_cat.jpg',
                     'https://creativecommons.org/licenses/by/4.0/', 'Изображение изменено'):
        assert fragment in item['credit']



def test_restricted_original_has_no_replacement_search(monkeypatch):
    def query(_client, _deadline, params):
        assert 'aisha1' in params
        return {'allimages': [image_info('Restricted cat.jpg', license_path='by-nc', declared='CC BY-NC 4.0')]}

    monkeypatch.setattr(rights, '_query', query)
    monkeypatch.setattr(rights, 'plan_image_searches', lambda *_: pytest.fail('license already verified'))
    item, = rights.review_images(extraction(), 'commercial', True, True)['items']
    assert item['rights']['action'] == 'restricted'
    assert not {'replacement', 'replacements'} & item.keys()



def test_all_reverse_engines_failed(monkeypatch):
    def reverse(copies, *, provider):
        result = SearchResult('unavailable', [], [{'provider': provider, 'status': 'unavailable'}], provider)
        return {sha: result for sha in copies}

    monkeypatch.setattr(rights, 'search_previews', reverse)
    monkeypatch.setattr(rights, '_query', lambda *_: {})
    item, = rights.review_images(extraction(), 'commercial', True, False, {SHA256: b'preview'})['items']
    assert item['search_status'] == 'failed'
    assert item['source'] is None and 'credit' not in item
    assert image_cards({'items': [item]})[0]['status'] == 'failed'



def test_local_review_does_not_make_external_requests(monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError('request while offline')

    monkeypatch.setattr(rights, 'plan_image_searches', fail)
    monkeypatch.setattr(rights, 'search_previews', fail)
    monkeypatch.setattr(rights, '_query', fail)
    result = rights.review_images(extraction(), 'unspecified', False, True)
    assert result['status'] == 'local_only'
    assert result['items'][0]['search_status'] == 'disabled'



def test_reverse_and_commons_process_all_unique_images(monkeypatch):
    assets = extraction()
    assets['images'] = [assets['images'][0] | {'sha256': f'{i:064x}', 'sha1': f'{i:040x}'} for i in range(13)]
    previews = {image['sha256']: b'sample' for image in assets['images']}
    searched, hashes = set(), set()

    def reverse(copies, *, provider):
        searched.update((sha, provider) for sha in copies)
        return {sha: SearchResult('no_results', [], [], provider) for sha in copies}

    def query(_client, _deadline, params):
        hashes.add(params['aisha1'])
        return {}

    monkeypatch.setattr(rights, 'search_previews', reverse)
    monkeypatch.setattr(rights, '_query', query)
    review = rights.review_images(assets, 'commercial', True, False, previews)
    assert review['checked'] == len(hashes) == 13
    assert searched == {(sha, provider) for sha in previews for provider in ('yandex', 'lens')}



def test_model_cannot_supply_links_or_replacement_queries(monkeypatch):
    monkeypatch.setattr(deepseek, '_key', lambda *_args, **_kwargs: 'fake')
    monkeypatch.setattr(deepseek, '_generation', lambda *_: {'queries': [
        {'id': 'I1', 'source': 'https://example.org', 'replacement': 'ginger cat'},
        {'id': 'I2', 'source': 'Mountain evening lake'},
        {'id': 'unknown', 'source': 'copy'},
    ]})
    plan = deepseek.plan_image_searches([{'id': 'I1'}, {'id': 'I2'}], 'commercial')
    assert plan['queries'] == {'I2': {'source': 'Mountain evening lake'}}


def test_slide_relationship_locations_and_ephemeral_previews(tmp_path):
    pptx = tmp_path / 'fixture.pptx'
    raster = BytesIO()
    Image.new('RGB', (200, 160), 'red').save(raster, format='PNG')
    slide = '<sld xmlns:r="urn:rs"><p><t>Ginger domestic cat</t></p><pic><cNvPr descr="Pet on a bench"/><blip r:embed="rIdImg"/></pic></sld>'
    rels = '<Relationships><Relationship Id="rIdImg" Type="urn:test/image" Target="../media/image1.png"/></Relationships>'
    with ZipFile(pptx, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types><Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/></Types>')
        archive.writestr('ppt/presentation.xml', '<presentation/>')
        for n in (1, 2):
            archive.writestr(f'ppt/slides/slide{n}.xml', slide)
            archive.writestr(f'ppt/slides/_rels/slide{n}.xml.rels', rels)
        archive.writestr('ppt/media/image1.png', raster.getvalue())
    previews = {}
    data = extract(pptx, pptx.name, previews=previews)
    media, = data['images']
    assert media['sha256'] == hashlib.sha256(raster.getvalue()).hexdigest()
    assert [value['location'] for value in media['placements']] == ['Слайд 1', 'Слайд 2']
    assert media['placements'][0]['description'] == 'Pet on a bench'
    assert media['placements'][1]['context'] == 'Ginger domestic cat'
    assert previews[media['sha256']].startswith(bytes.fromhex('ffd8'))
    assert 'previews' not in data


def _photo(c="red"):
    import base64
    data = BytesIO()
    Image.new('RGB', (180, 110), c).save(data, format='JPEG')
    return base64.b64encode(data.getvalue()).decode('ascii')


def _cc0_info(title, sha1):
    info = image_info(title, sha1, declared='CC0')
    info['extmetadata']['LicenseUrl']['value'] = 'https://creativecommons.org/publicdomain/zero/1.0/'
    return info








def test_sharealike_and_cc0_explain_terms_for_original(monkeypatch):
    sharealike = image_info('Ginger domestic cat.jpg', license_path='by-sa', declared='CC BY-SA 4.0')
    monkeypatch.setattr(rights, '_query', lambda _c, _d, params: {'allimages': [sharealike]} if 'aisha1' in params else {})
    original, = rights.review_images(extraction(), 'commercial', True, False)['items']
    assert original['rights']['category'] == 'cc_by_sa'
    assert original['rights']['action'] == 'credit'
    assert 'ShareAlike' in original['rights']['changes']
    modified, = rights.review_images(extraction(), 'commercial_modified', True, False)['items']
    assert modified['rights']['action'] == 'conditional' and 'credit' not in modified

    free = _cc0_info('Ginger domestic cat.jpg', SHA1)
    monkeypatch.setattr(rights, '_query', lambda *_: {'allimages': [free]})
    item, = rights.review_images(extraction(), 'commercial', True, False)['items']
    assert item['rights']['action'] == 'keep' and item['rights']['category'] == 'cc0'
    assert 'credit' not in item and 'replacements' not in item


def test_pixabay_stock_terms_and_daily_cache(monkeypatch, tmp_path):
    import json
    from time import monotonic
    from app import pixabay
    from app.db import init_db
    from app.photo_license import commercial_conditions

    monkeypatch.setattr(settings, 'database_path', str(tmp_path / 'test.sqlite3'))
    monkeypatch.setattr(settings, 'pixabay_api_key', SecretStr('private-test-key'))
    init_db()
    calls = []

    def load(_client, endpoint, params, *_):
        assert endpoint == 'https://pixabay.com/api/'
        assert params['key'] == 'private-test-key'
        calls.append(endpoint)
        return json.dumps({'hits': [{'pageURL': 'https://pixabay.com/photos/cat-12345/', 'id': 12345,
                                      'user': 'Example', 'tags': 'cat, animal',
                                      'webformatURL': 'https://cdn.pixabay.com/photo/2025/cat.jpg'}]}).encode()

    monkeypatch.setattr(pixabay, '_read', load)
    one, = pixabay.lookup(None, monotonic() + 5, image_id='12345')
    repeated, = pixabay.lookup(None, monotonic() + 5, image_id='12345')
    assert one == repeated and len(calls) == 1
    rights_record = commercial_conditions([pixabay.material(one) | {'match_kind': 'pixels'}],
                                          branded=False, modified=False)
    assert rights_record['action'] == 'keep' and rights_record['category'] == 'stock'
    assert 'перепродажу' in rights_record['warning']
    assert 'private-test-key' not in str(one)


def test_conflicting_license_and_missing_author_differ(monkeypatch):
    by = image_info('First.jpg')
    nc = image_info('Second.jpg', license_path='by-nc', declared='CC BY-NC 4.0')
    monkeypatch.setattr(rights, '_query', lambda *_: {'allimages': [by, nc]})
    item, = rights.review_images(extraction(), 'commercial', True, False)['items']
    assert item['source'] is None
    assert image_cards({'items': [item]})[0]['status'] == 'not_found'

    del by['extmetadata']['Artist']
    monkeypatch.setattr(rights, '_query', lambda *_: {'allimages': [by]})
    item, = rights.review_images(extraction(), 'commercial', True, False)['items']
    card, = image_cards({'items': [item]})
    assert card['status'] == 'restricted' and 'credit' not in card
    assert card['source_name'] == 'Wikimedia Commons'


def test_deterministic_queries_continue_and_ai_timeout_isolated(monkeypatch):
    extraction_data = extraction()
    asset = extraction_data['images'][0]
    asset['placements'][0]['description'] = 'Первый описательный запрос'
    asset['placements'][0]['context'] = 'Второй описательный запрос'
    events = []

    def search(_client, _deadline, params):
        if 'aisha1' in params:
            return {'allimages': []}
        events.append(params['gsrsearch'])
        return {}

    def planner(*_):
        assert events == ['Первый описательный запрос', 'Второй описательный запрос']
        raise TimeoutError

    monkeypatch.setattr(rights, '_query', search)
    monkeypatch.setattr(rights, 'plan_image_searches', planner)
    review = rights.review_images(extraction_data, 'commercial', True, True, use_cache=False)
    assert review['items'][0]['search_status'] == 'completed'
    assert review['model_status'] == 'unavailable'


def test_confirmed_evidence_cache_and_bypass(monkeypatch, tmp_path):
    from app.db import init_db

    monkeypatch.setattr(settings, 'database_path', str(tmp_path / 'cache.sqlite3'))
    init_db()
    calls = []
    def search(*_):
        calls.append(True)
        return {'allimages': [image_info('Exact.jpg')]} if len(calls) == 1 else {}

    monkeypatch.setattr(rights, '_query', search)
    args = (extraction(), 'commercial', True, False)
    original = rights.review_images(*args)['items'][0]
    assert original['source']['license']['kind'] == 'cc_by'
    cached = rights.review_images(*args)['items'][0]
    assert cached['diagnostics']['resolution'] == 'cache'
    assert cached['source'] == original['source'] and len(calls) == 1
    fresh = rights.review_images(*args, use_cache=False)['items'][0]
    assert fresh['source'] is None and len(calls) == 2


def test_partial_search_is_not_a_negative_licence_result():
    assert image_cards({'items': [{'search_status': 'partial'}]})[0]['status'] == 'partial'


def _record_checked_urls(checked):
    def check(_asset, _previews, urls, *_args, **_kwargs):
        checked.extend(urls)
        return {'pages': [{'url': url, 'status': 'checked'} for url in urls]}
    return check


def test_irrelevant_page_error_is_nonblocking_but_known_source_denial_remains():
    state = rights._state()
    state['engines'] = ['found', 'no_results']
    state['commons'] = 'checked'
    state['pages'] = [
        {'url': 'https://example.org/gallery', 'status': 'unavailable'},
        {'url': 'https://museum.example.org/image', 'status': 'checked'},
    ]
    assert rights._blocking_gaps(state) == []
    state['pages'].append({'url': 'https://backiee.com/wallpaper/other/2', 'status': 'unavailable',
                           'shared_reference': True})
    assert rights._blocking_gaps(state) == []
    state['pages'].append({'url': 'https://backiee.com/wallpaper/example/1', 'status': 'unavailable'})
    assert rights._blocking_gaps(state) == ['priority_source_unavailable']


def test_reverse_checks_indexed_media_even_when_the_search_page_is_filtered(monkeypatch):
    media = 'https://img.magnific.com/premium-photo/forest-lake_123-456.jpg'
    match = {'title': 'Wallpaper collection', 'url': 'https://example.org/gallery/collection',
             'thumbnail': 'https://example.org/thumb.png', 'original_image': media}
    monkeypatch.setattr(rights, 'search_previews', lambda *_args, **_kwargs: {
        SHA256: SearchResult('found', [match], [], 'yandex'),
    })
    checked = []
    monkeypatch.setattr(rights, '_check_pages', _record_checked_urls(checked))
    state = rights._state()
    rights._reverse({'sha256': SHA256}, b'image', {}, state, rights.AuditWeb(), 'yandex')
    assert checked == [media, match['thumbnail']]
    assert state['materials'] == []


def test_planner_sends_several_distinct_safe_queries(monkeypatch):
    monkeypatch.setattr(deepseek, 'is_configured', lambda *_: True)
    monkeypatch.setattr(deepseek, 'active_provider', lambda: 'deepseek')
    monkeypatch.setattr(deepseek, '_credentials', lambda *_: 'fixture')
    monkeypatch.setattr(deepseek, '_generation', lambda *_: {'queries': [
        {'id': 'I1', 'terms': ['Alpine valley 12345', 'Alpine valley 12345', 'John Doe mountains',
                               'https://bad.example.com/my-url']},
        {'id': 'I99', 'terms': ['fictional image']},
    ]})
    plan = deepseek.plan_image_searches([{'id': 'I1'}, {'id': 'I2'}], 'commercial')
    assert plan['queries'] == {'I1': {'source': 'Alpine valley 12345', 'terms': ['Alpine valley 12345', 'John Doe mountains']}}


def test_numeric_commons_path_is_checked_before_general_search_results(monkeypatch):
    media = ('https://upload.wikimedia.org/wikipedia/commons/thumb/7/7a/Desk_Light.jpg/'
             '250px-Desk_Light.jpg')
    match = {'title': 'Category', 'url': 'https://commons.wikimedia.org/wiki/Category:Lamps',
             'thumbnail': media, 'original_image': media}
    other = {'title': 'A related page', 'url': 'https://example.org/photo/1', 'thumbnail': ''}
    monkeypatch.setattr(rights, 'search_previews', lambda *_args, **_kwargs: {
        SHA256: SearchResult('found', [other, match], [{'provider': 'yandex', 'status': 'found'}], 'yandex'),
    })
    checked = []
    monkeypatch.setattr(rights, '_check_pages', _record_checked_urls(checked))
    state = rights._state()
    rights._reverse({'sha256': SHA256}, b'image', {}, state, rights.AuditWeb(), 'yandex')
    assert checked == ['https://commons.wikimedia.org/wiki/File:Desk_Light.jpg', other['url'], media]
    assert state['attempts'][0]['indexed_sources'] == 1
    assert not state['materials']


def test_reverse_promotes_a_lori_filename_from_late_index_results(monkeypatch):
    ordinary = [{'url': f'https://example.org/p/{index}', 'title': 'Image', 'positions': [index]}
                for index in range(1, 259)]
    late = {'url': '', 'original_image': 'https://publisher.example.org/upload/lori-0001608469-landscape.jpg',
            'title': 'Image', 'positions': [259]}
    monkeypatch.setattr(rights, 'search_previews', lambda *_args, **_kwargs: {
        SHA256: SearchResult('found', [*ordinary, late], [{'provider': 'yandex', 'status': 'found'}], 'yandex'),
    })
    checked = []
    monkeypatch.setattr(rights, '_check_pages', _record_checked_urls(checked))
    state = rights._state()
    rights._reverse({'sha256': SHA256}, b'image', {}, state, rights.AuditWeb(), 'yandex')
    assert checked[0] == 'https://lori.ru/1608469' and len(checked) == 260
    assert state['queue'][rights.source_key(checked[0])]['positions'] == [259]
    assert not state['materials']


def test_source_queue_defers_429_but_never_repeats_403(monkeypatch):
    from time import monotonic

    slow, denied, normal = (f'https://{kind}.example.org/image' for kind in ('wait', 'denied', 'normal'))
    calls = []

    def check(_asset, _previews, urls, *_args, **_options):
        pages = []
        for url in urls:
            if url == slow and url not in calls:
                status, transport = 'unavailable', {'http': 429, 'retry_at': monotonic() + 20}
            elif url == denied:
                status, transport = 'unavailable', {'http': 403, 'retry_at': monotonic() + 20}
            else:
                status, transport = 'checked', {}
            calls.append(url)
            pages.append({'url': url, 'status': status, 'transport': transport})
        return {'pages': pages}

    monkeypatch.setattr(rights, '_check_pages', check)
    state = rights._state()
    for url in (slow, denied, normal):
        rights._enqueue_source(state, url, 'page', 1, 'yandex', 'indexed_page')
    rights._drain_sources({}, {}, state, None, monotonic() + 1)
    slow_task = state['queue'][rights.source_key(slow)]
    assert slow_task['status'] == 'deferred' and calls == [slow, denied, normal]
    slow_task['retry_at'] = monotonic() - 1
    rights._drain_sources({}, {}, state, None, monotonic() + 1)
    assert slow_task['status'] == 'checked' and slow_task['attempts'] == 2
    assert calls == [slow, denied, normal, slow]
