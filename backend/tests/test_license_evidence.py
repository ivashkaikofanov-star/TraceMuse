import base64
import json
from io import BytesIO

import pytest
from PIL import Image
from pypdf import PdfReader

from app import license_evidence, rights, web_images
from app.extraction import extract
from app.public_web import FetchError, PublicResponse
from app.reverse_search import license_links


CC_BY = 'https://creativecommons.org/licenses/by/4.0/'
CC0 = 'https://creativecommons.org/publicdomain/zero/1.0/'
WINDOWS_EXIFTOOL = 'C:/VS CODE/exiftool-13.64_64/exiftool.exe'


def test_prioritize_stock_cards_and_ignore_proxies_and_reposts():
    paths = [
        'https://ca.pinterest.com/pin/a', 'https://storage.googleapis.com/file',
        'https://sub.vk.ru/test', 'https://mavink.com/photo', 'https://sprashivalka.com/question',
        'https://avatars.mds.yandex.net/search', 'https://freepik.com.example.org/media',
        'https://www.pexels.com/photo/forest-123/', 'https://www.freepik.com/free-photo/forest_124.htm',
        'https://commons.wikimedia.org/wiki/File:Forest.jpg', 'https://author.example.org/work',
    ]
    rows = [{'url': url, 'title': url} for url in paths]
    assert [row['url'] for row in license_links(rows)] == [paths[i] for i in (9, 8, 7, 6, 10)]
    assert [row['url'] for row in license_links(rows[:7] + rows[10:])] == [paths[6], paths[10]]


@pytest.mark.parametrize(('page_html', 'source'), [
    ('<script type="application/ld+json">{"@type":"CreativeWork","image":"/photo.jpg",'
     f'"license":"{CC_BY}","creator":{{"name":"Alice"}}}}</script>', 'JSON-LD на сайте'),
    ('<div itemscope itemtype="https://schema.org/ImageObject">'
     '<img itemprop="contentUrl" src="/photo.jpg">'
     f'<a itemprop="license" href="{CC_BY}">CC BY</a>'
     '<span itemprop="creator">Alice</span></div>', 'Microdata на сайте'),
])
def test_cascade_extracts_license_bound_to_image(page_html, source):
    page = 'https://example.org/work'
    media = 'https://example.org/photo.jpg'
    result = license_evidence.extract_license(page, media, page_data=page_html.encode())
    assert result['source'] == source
    assert result['license']['kind'] == 'cc_by'
    assert result['author'] == 'Alice'
    other = license_evidence.extract_license(page, 'https://example.org/different.jpg', page_data=page_html.encode())
    assert not other.get('license')


def test_copyright_notice_without_permission_stays_a_notice():
    body = b'<script type="application/ld+json">{"@type":"ImageObject","contentUrl":"/photo.jpg","copyrightNotice":"Copyright Alice"}</script>'
    result = license_evidence.extract_license('https://example.org/work', 'https://example.org/photo.jpg', page_data=body)
    assert result['source'] == 'JSON-LD на сайте'
    assert result['notice'] == 'Copyright Alice'
    assert not result.get('license')


@pytest.mark.parametrize(('configured', 'available', 'expected'), [
    ('', ('default-exiftool',), 'default-exiftool'),
    ('custom-exiftool', ('default-exiftool', 'custom-exiftool', 'exiftool'), 'custom-exiftool'),
    ('missing-exiftool', ('exiftool',), 'exiftool'),
])
def test_exiftool_resolves_local_default_and_path(monkeypatch, tmp_path, configured, available, expected):
    assert license_evidence.DEFAULT_EXIFTOOL_PATH == WINDOWS_EXIFTOOL
    default = str(tmp_path / 'default-exiftool')
    monkeypatch.setattr(license_evidence, 'DEFAULT_EXIFTOOL_PATH', default)
    monkeypatch.setattr(license_evidence.settings, 'exiftool_path', configured)
    paths = {default if name == 'default-exiftool' else name for name in available}
    monkeypatch.setattr(license_evidence.shutil, 'which', lambda path: path if path in paths else None)
    assert license_evidence._exiftool_executable() == (default if expected == 'default-exiftool' else expected)


@pytest.mark.parametrize(('statement_text', 'licence', 'bound', 'expected'), [
    ('CC BY 4.0', '', True, 'cc_by'),
    ('This image is licensed under CC BY 4.0.', '', True, 'cc_by'),
    (f'Guide to <a href="{CC_BY}">CC BY</a>', '', True, None),
    ('Copyright Alice', '', True, None),
    ('Copyright Alice', CC_BY, True, 'cc_by'),
    ('CC BY 4.0', CC0, True, 'conflict'),
    ('CC BY 4.0', CC_BY, False, None),
])
def test_exiftool_uses_image_bound_rights_statement(monkeypatch, statement_text, licence, bound, expected):
    page = 'https://creator.example.org/photo'
    media = 'https://creator.example.org/media.jpg'
    terms = 'https://creator.example.org/rights'
    monkeypatch.setattr(license_evidence.shutil, 'which', lambda _: 'exiftool')

    def run(arguments, **kwargs):
        assert '-XMP-dc:Rights' in arguments and '-XMP-xmpRights:WebStatement' in arguments
        return license_evidence.subprocess.CompletedProcess(arguments, 0,
            stdout=json.dumps([{'WebStatement': terms, 'Rights': 'Copyright Alice', 'Creator': ['Alice'],
                                'License': licence}]).encode())

    def read(url, _deadline, _limit):
        if url == media:
            return PublicResponse(url, 'image/jpeg', b'fixture')
        assert url == terms
        return PublicResponse(url, 'text/html', f'<p>{statement_text}</p>'.encode())

    monkeypatch.setattr(license_evidence.subprocess, 'run', run)
    result = license_evidence.extract_license(page, media, page_data=b'', read=read, image_on_page=bound)
    assert result['source'] == 'ExifTool · IPTC/XMP'
    assert result['url'] == terms
    assert ('conflict' if result.get('conflict') else result.get('license', {}).get('kind')) == expected
    if expected == 'cc_by':
        assert result['author'] == 'Alice'
    else:
        assert 'author' not in result and result['metadata_hints']['author_hint'] == 'Alice'


def test_metadata_conflicts_and_cannot_grant_rights_via_unrelated_site(monkeypatch):
    page = 'https://creator.example.org/photo'
    media = 'https://creator.example.org/media.jpg'
    monkeypatch.setattr(license_evidence, '_exiftool_executable', lambda: 'exiftool')
    metadata = {'WebStatement': 'https://other.example.org/terms'}
    monkeypatch.setattr(license_evidence, '_image_metadata', lambda *_: metadata)

    def unexpected_read(*_):
        pytest.fail('An unrelated rights page should not be read')

    kwargs = {'page_data': b'', 'image_on_page': True, 'image_data': b'fixture', 'read': unexpected_read}
    assert 'license' not in license_evidence.extract_license(page, media, **kwargs)
    metadata['WebStatement'] = CC0
    assert 'license' not in license_evidence.extract_license(page, media, **kwargs)
    metadata['License'] = CC0
    assert 'license' not in license_evidence.extract_license(page, 'https://other.example.org/media.jpg', **kwargs)
    result = license_evidence.extract_license(page, media, declarations=[('JSON-LD', {'license': CC_BY})], **kwargs)
    assert result.get('conflict') is True and 'license' not in result
    result = license_evidence.extract_license(page, media, declarations=[('JSON-LD', {'copyrightNotice': 'Alice'})],
                                             **kwargs)
    assert result['license']['kind'] == 'cc0'


def test_stock_rules_require_image_and_keep_unsplash_plus_separate():
    page = 'https://www.freepik.com/free-photo/forest_123.htm'
    media = 'https://img.freepik.com/free-photo/forest_12-123.jpg'
    result = license_evidence.extract_license(page, media, page_data=b'', image_on_page=True)
    assert result['source'] == 'Правило Freepik'
    assert result['license']['attribution_required'] is True
    assert not license_evidence.extract_license(page, media, page_data=b'', image_on_page=False)

    page = 'https://unsplash.com/photos/forest-Abcde123456'
    html = b'<p>Free to use under the <a href="/license">Unsplash License</a></p>'
    free = license_evidence.extract_license(page, 'https://images.unsplash.com/photo-1', page_data=html, image_on_page=True)
    plus = license_evidence.extract_license(page, 'https://plus.unsplash.com/premium_photo-1', page_data=html, image_on_page=True)
    assert free['license']['kind'] == 'unsplash'
    assert free['license']['attribution_required'] is False
    assert not plus
    assert not license_evidence.extract_license(page, 'https://images.unsplash.com/photo-1',
                                               page_data=b'', image_on_page=True)


def test_professional_catalog_rejects_other_ids_unofficial_hosts_and_non_cards():
    card = 'https://www.istockphoto.com/vector/fixture-gm1234567-123456'
    media = 'https://media.istockphoto.com/id/1234567/vector/fixture.jpg'
    evidence = license_evidence.extract_license(card, media, page_data=b'', image_on_page=True)
    assert evidence['license']['kind'] == 'paid_license_required'
    for page, picture, bound in [(card, media, False), (card, media.replace('1234567', '1234568'), True),
                                 (card, media.replace('.com/', '.com.example.org/'), True),
                                 ('https://www.istockphoto.com/legal/license-agreement', media, True)]:
        assert not license_evidence.extract_license(page, picture, page_data=b'', image_on_page=bound).get('license')


def test_istock_reads_scoped_portfolio_credit():
    card = 'https://www.istockphoto.com/vector/fixture-gm1234567-123456'
    media = 'https://media.istockphoto.com/id/1234567/vector/fixture.jpg'
    body = b'<aside><a href="/portfolio/someone">Suggested Artist</a></aside><p>Credit: <a href="/portfolio/fixture">Fixture Artist</a></p>'
    evidence = license_evidence.extract_license(card, media, page_data=body, image_on_page=True)
    assert evidence['author'] == 'Fixture Artist'


def test_freepik_403_has_specific_manual_review(monkeypatch):
    url = 'https://www.freepik.com/free-photo/forest_123.htm'

    def read(*_):
        raise FetchError('сайт ответил HTTP 403')

    assert license_evidence.extract_license(url, 'https://img.freepik.com/free-photo/forest.jpg', read=read)['manual_review']
    monkeypatch.setattr(web_images, 'fetch', read)
    result, _ = web_images.compare_links([], [url], {})
    assert 'Требуется ручная проверка' in result['pages'][0]['reason']


def test_commons_licensing_section_supplies_evidence_and_author():
    page = 'https://commons.wikimedia.org/wiki/File:Forest.jpg'
    data = ('<table><tr><td id="fileinfotpl_aut">Author</td><td>Alice</td></tr></table>'
            '<div class="mw-heading"><h2 id="Licensing">Licensing</h2></div>'
            f'<div>Released under <a href="{CC_BY}">CC BY 4.0</a></div>'
            '<div class="mw-heading"><h2>File history</h2></div>').encode()
    result = license_evidence.extract_license(page, 'https://upload.wikimedia.org/photo.jpg', page_data=data)
    assert result['source'] == 'Wikimedia Commons'
    assert result['url'] == page + '#Licensing'
    assert result['license']['kind'] == 'cc_by'
    assert result['notice'] == 'Released under CC BY 4.0'
    assert result['author'] == 'Alice'


def test_unsplash_page_rule_does_not_apply_to_its_other_images():
    page = 'https://unsplash.com/photos/photo-123456789'
    media = 'https://images.unsplash.com/photo-related.jpg'
    result = license_evidence.extract_license(page, media, page_data=b'', image_on_page=True, image_primary=False)
    assert not result.get('license')
