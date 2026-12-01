import json
from io import BytesIO
from time import monotonic

import pytest
from PIL import Image, ImageDraw

from app import public_web, rights, web_images
from app.extraction import extract
from app.public_web import FetchError, PublicResponse
from app.reverse_search import SearchResult


def test_ria_gallery_credits_are_bound_to_their_own_photo():
    document = b''.join((f'<div class="photoview__open"><img src="/images/{identifier}.jpg">'
                         f'<a href="https://riamediabank.ru/images/item/{identifier}"></a>'
                         f'<span class="photoview__copyright">RIA / {author}</span></div>').encode()
                        for identifier, author in [('1029384', 'Anna'), ('5647382', 'Ivan')])
    page = PublicResponse('https://ria.ru/gallery.html', 'text/html', document)
    gallery = web_images._ria_gallery(page)
    assert gallery['https://ria.ru/images/1029384.jpg']['author_hint'] == 'Anna'
    assert gallery['https://ria.ru/images/5647382.jpg']['author_hint'] == 'Ivan'
    assert gallery['https://ria.ru/images/5647382.jpg']['source_leads'] == ['https://riamediabank.ru/media/5647382.html']


def test_adobe_checks_the_small_preview_of_the_same_asset_only():
    first = 'https://as1.ftcdn.net/jpg/01/01/01/01/1000_F_6789123_preview.jpg'
    next_photo = first.replace('6789123', '6789124')
    page = PublicResponse('https://stock.adobe.com/images/photo/6789123', 'text/html',
                          f'<img src="{first}"><img src="{next_photo}">'.encode())
    _, entries = web_images._page_images(page, {})
    assert [url for url, _ in entries] == [first, first.replace('1000_F_', '240_F_'), next_photo]


def raster(tmp_path):
    picture = Image.new('RGB', (360, 240), '#76cce1')
    draw = ImageDraw.Draw(picture)
    draw.polygon([(0, 240), (110, 56), (240, 240)], fill='#18634e')
    draw.ellipse((220, 23, 306, 103), fill='#f0ca63')
    draw.rectangle((0, 154, 360, 240), fill='#4235a9')
    draw.ellipse((18, 171, 105, 216), fill='#ee7668')
    path = tmp_path / 'photo.jpg'
    picture.save(path, quality=95)
    return picture, path


def install_pages(monkeypatch, pages):
    def fetch(url, _deadline, _limit):
        if url not in pages:
            raise FetchError('сайт ответил HTTP 404')
        value = pages[url]
        if isinstance(value, Exception):
            raise value
        kind, data = value
        return PublicResponse(url, kind, data)
    monkeypatch.setattr(web_images, 'fetch', fetch)
    monkeypatch.setattr(rights, '_query', lambda *_args: {})


@pytest.mark.parametrize(('licence_path', 'action'), [
    ('licenses/by/4.0/', 'credit'),
    ('publicdomain/zero/1.0/', 'keep'),
    ('licenses/by-nc/4.0/', 'restricted'),
    (None, 'unverified'),
])
def test_public_web_page_needs_an_image_specific_licence(tmp_path, monkeypatch, licence_path, action):
    _, path = raster(tmp_path)
    previews = {}
    ex = extract(path, path.name, previews=previews)
    photo = 'https://files.example.net/photo.jpg'
    origin = 'https://museum.example.org/collection/photo'
    copy = 'https://journal.example.com/article'
    licence = 'https://creativecommons.org/' + (licence_path or 'licenses/by/4.0/')
    declaration = {'@type': 'ImageObject', 'contentUrl': photo if licence_path else '/different.jpg',
                   'license': licence, 'creator': {'name': 'Example Author'}}
    origin_html = '<meta property="og:image" content="'+photo+'"><meta property="og:site_name" content="Example Museum">' \
                  '<link rel="license" href="'+licence+'"><script type="application/ld+json">' + json.dumps(declaration) + '</script>'
    install_pages(monkeypatch, {
        copy: ('text/html', f'<meta property="og:image" content="{photo}"><a rel="original" href="{origin}">Source</a>'.encode()),
        origin: ('text/html', origin_html.encode()),
        photo: ('image/jpeg', path.read_bytes()),
    })
    item, = rights.review_images(ex, 'commercial', True, False, report_previews=previews,
                                reference=('sources.pptx', [copy]))['items']
    assert item['rights']['action'] == action
    assert any(link['url'] == origin and link['verification'] == 'verified' for link in item['web_matches'])
    if action == 'credit':
        assert origin in item['credit'] and 'Example Author' in item['credit']
    if licence_path:
        assert item['source']['url'] == origin
    else:
        assert item['source'] is None


def test_blind_search_distinguishes_search_candidates_and_confirmed_resize(tmp_path, monkeypatch):
    picture, path = raster(tmp_path)
    previews = {}
    ex = extract(path, path.name, previews=previews)
    photo = 'https://assets.example.net/preview.jpg'
    found = 'https://artist.example.com/portfolio'
    unavailable = 'https://archive.example.org/post'
    resized = BytesIO()
    picture.resize((240, 160)).save(resized, 'JPEG', quality=61)
    install_pages(monkeypatch, {
        found: ('text/html', f'<meta property="og:title" content="Mountain evening"><meta property="og:image" content="{photo}">'.encode()),
        photo: ('image/jpeg', resized.getvalue()),
        unavailable: FetchError('сайт ответил HTTP 403'),
    })

    def reverse(copies, *, provider):
        assert copies == previews
        result = SearchResult('found', [
            {'title': 'Mountain evening', 'url': found, 'thumbnail': photo},
            {'title': 'Archive', 'url': unavailable, 'thumbnail': photo},
        ], [{'provider': 'yandex', 'status': 'found'}], 'yandex')
        if provider == 'lens':
            result = SearchResult('no_results', [], [{'provider': 'lens', 'status': 'no_results'}], 'lens')
        return {sha: result for sha in copies}

    monkeypatch.setattr(rights, 'search_previews', reverse)
    review = rights.review_images(ex, 'commercial', True, False, previews, report_previews=previews)
    item, = review['items']
    matches = {link['url']: link for link in item['web_matches']}
    confirmed, failed = matches[found], matches[unavailable]
    assert matches[photo]['match_kind'] == 'transformed'
    assert [attempt['provider'] for attempt in item['reverse_attempts']] == ['Яндекс', 'Google Lens']
    assert confirmed['url'] == found and confirmed['match_kind'] == 'transformed'
    assert failed['verification'] == 'unavailable' and '403' in failed['reason']
    assert item['rights']['action'] == 'unverified'


def test_empty_visual_index_still_uses_metadata_for_text_search(tmp_path, monkeypatch):
    picture, path = raster(tmp_path)
    description = Image.Exif()
    description[270] = 'Mountain evening lake'
    picture.save(path, exif=description)
    previews = {}
    ex = extract(path, path.name, previews=previews)
    monkeypatch.setattr(rights, 'search_previews', lambda images, *, provider: {
        sha: SearchResult('no_results', [], [], provider) for sha in images
    })
    terms = []

    def search(_client, _deadline, params):
        if 'gsrsearch' in params:
            terms.append(params['gsrsearch'])
        return {}

    monkeypatch.setattr(rights, '_query', search)
    item, = rights.review_images(ex, 'commercial', True, False, previews, report_previews=previews)['items']
    assert item['search_status'] == 'completed'
    assert terms == ['Mountain evening lake']


def test_backiee_requires_exact_file_and_fetched_terms(tmp_path, monkeypatch):
    _, path = raster(tmp_path)
    previews = {}
    ex = extract(path, path.name, previews=previews)
    page = 'https://backiee.com/wallpaper/photo/1234'
    photo = 'https://backiee.com/static/wallpapers/photo.jpg'
    install_pages(monkeypatch, {
        page: ('text/html', f'<meta property="og:image" content="{photo}">'.encode()),
        photo: ('image/jpeg', path.read_bytes()),
        web_images.BACKIEE_TERMS: ('text/html', b'<h2>Personal, non-commercial use</h2><p>Any commercial use requires permission from the original copyright holder.</p>'),
    })
    item, = rights.review_images(ex, 'commercial', True, False, report_previews=previews,
                                reference=('reference.pptx', [page]))['items']
    assert item['rights']['action'] == 'restricted'
    assert item['source']['license']['url'] == web_images.BACKIEE_TERMS


def test_crop_remains_a_possible_match(tmp_path, monkeypatch):
    picture, path = raster(tmp_path)
    previews = {}
    ex = extract(path, path.name, previews=previews)
    crop = BytesIO()
    picture.crop((60, 0, 300, 240)).save(crop, 'JPEG', quality=80)
    media = 'https://artist.example.com/crop.jpg'
    install_pages(monkeypatch, {media: ('image/jpeg', crop.getvalue())})
    item, = rights.review_images(ex, 'commercial', True, False, report_previews=previews,
                                reference=('references.pptx', [media]))['items']
    assert item['web_matches'][0]['verification'] == 'possible'
    assert item['rights']['action'] == 'unverified'


def test_animated_comparison_requires_the_complete_file():
    first = Image.new('RGB', (160, 120), 'orange')
    animation = []
    for color in ('green', 'blue'):
        buffer = BytesIO()
        first.save(buffer, 'GIF', save_all=True, append_images=[Image.new('RGB', first.size, color)])
        animation.append(web_images._image(buffer.getvalue()))
    asset = {'sha256': animation[0]['sha256'], 'frames': 2}
    assert web_images._match(asset, animation[0], None)[1] == 'bytes'
    assert web_images._match(asset, animation[1], None) is None


def test_provided_links_cover_later_slides_in_batches_and_mark_pending_per_image(tmp_path, monkeypatch):
    _, path = raster(tmp_path)
    original = path.read_bytes()
    previews = {}
    first = extract(path, path.name, previews=previews)['images'][0] | {'location': 'Слайд 23'}
    Image.new('RGB', (200, 150), 'green').save(path)
    second = extract(path, path.name, previews=previews)['images'][0] | {'location': 'Слайд 2'}
    extraction = {'format': 'PPTX', 'images': [first, second], 'links': []}
    urls = [f'https://fixture.example.org/photos/{i}' for i in range(1, 24)]
    reference = [{'url': url, 'slides': [i]} for i, url in enumerate(urls, 1)]
    media = 'https://fixture.example.org/photo.jpg'
    html = (f'<script type="application/ld+json">{{"@type":"ImageObject","contentUrl":"{media}",'
            '"license":"https://creativecommons.org/publicdomain/zero/1.0/"}</script>').encode()
    pages = {url: ('text/html', b'<p>Missing media</p>') for url in urls}
    pages[urls[-1]] = ('text/html', html)
    pages[media] = ('image/jpeg', original)
    install_pages(monkeypatch, pages)
    review = rights.review_images(extraction, 'commercial', True, False, report_previews=previews,
                                  use_cache=False, reference=('fixture.pptx', reference))
    assert review['linked_check']['received'] == review['linked_check']['processed'] == 23
    assert review['linked_check']['pending'] == 0
    assert review['items'][0]['rights']['category'] == 'cc0'
    assert urls[-1] not in {page['url'] for page in review['items'][1]['diagnostics']['pages']}

    original_compare = web_images.compare_links
    monkeypatch.setattr(web_images, 'compare_links', lambda *args, **kwargs:
                        original_compare(*args, **(kwargs | {'deadline': monotonic() - 1})))
    review = rights.review_images(extraction, 'commercial', True, False, report_previews=previews,
                                  use_cache=False, reference=('fixture.pptx', reference[-1:]))
    assert review['linked_check']['pending'] == 1
    assert 'linked_source_pending' in review['items'][0]['diagnostics']['blocking_gaps']
    assert 'linked_source_pending' not in review['items'][1]['diagnostics']['blocking_gaps']


def test_public_fetch_revalidates_dns_at_each_redirect(monkeypatch):
    import socket

    def resolve(name, *_args, **_kwargs):
        ip = '93.184.216.34' if name == 'public.example.org' else '127.0.0.1'
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (ip, 443))]

    def connect(parsed, addresses, _deadline, _limit, _transport):
        assert parsed.hostname == 'public.example.org'
        assert addresses == ['93.184.216.34']
        return 'https://redirect.example.org/somewhere'

    monkeypatch.setattr(public_web.socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(public_web, '_fetch_direct', connect)
    with pytest.raises(FetchError, match='публичной сети'):
        public_web.fetch('https://public.example.org/', monotonic() + 5, 500)


def test_configured_proxy_reports_route_without_credentials(monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(public_web.settings, 'web_route', 'http_proxy')
    monkeypatch.setattr(public_web.settings, 'web_proxy_url', SecretStr('http://alice:private@proxy.example.org:3128'))
    monkeypatch.setattr(public_web, '_addresses', lambda *_: ['93.184.216.34'])
    requests = []

    def proxy(url, proxy_url, _deadline, _limit, transport):
        assert url == 'https://commons.wikimedia.org/wiki/File:Test.jpg'
        assert proxy_url.endswith('proxy.example.org:3128')
        requests.append(url)
        transport.update(http=200, header_seconds=0.1)
        return 'text/html', b'fixture', ''

    monkeypatch.setattr(public_web, '_fetch_proxy', proxy)
    response = public_web.fetch('https://commons.wikimedia.org/wiki/File:Test.jpg', monotonic() + 5, 500)
    assert requests and response.transport['mode'] == 'http_proxy' and response.transport['http'] == 200
    assert 'private' not in str(response.transport)


def test_https_redirect_cannot_downgrade(monkeypatch):
    monkeypatch.setattr(public_web, '_addresses', lambda *_: ['93.184.216.34'])
    monkeypatch.setattr(public_web, '_fetch_direct', lambda *_: 'http://example.org/card')
    with pytest.raises(FetchError, match='незащищённый адрес'):
        public_web.fetch('https://example.org/card', monotonic() + 5, 500)


def test_audit_respects_retry_after_and_does_not_retry_access_denied(monkeypatch):
    calls = []

    def fetch(url, *_):
        calls.append(url)
        if url.endswith('limit'):
            raise FetchError('HTTP 429', retry_after=60, transport={'http': 429})
        raise FetchError('HTTP 403', transport={'http': 403})

    monkeypatch.setattr(web_images, 'fetch', fetch)
    read = rights.AuditWeb()
    for suffix, expected in [('denied', 'HTTP 403'), ('limit', 'HTTP 429'), ('next', 'HTTP 429')]:
        with pytest.raises(FetchError, match=expected):
            read('https://example.org/' + suffix, monotonic() + 5, 1000)
    assert calls == ['https://example.org/denied', 'https://example.org/limit']


@pytest.mark.parametrize('yandex_available', [True, False])
def test_lens_finds_license_after_unhelpful_yandex(tmp_path, monkeypatch, yandex_available):
    _, path = raster(tmp_path)
    previews = {}
    ex = extract(path, path.name, previews=previews)
    page = 'https://artist.example.com/work-123'
    copy = 'https://example.org/redirected-photo'
    media = 'https://artist.example.com/media.jpg'
    declared = json.dumps({'@type': 'ImageObject', 'contentUrl': media,
                           'license': 'https://creativecommons.org/licenses/by/4.0/', 'creator': 'Jane'})
    install_pages(monkeypatch, {
        copy: ('text/html', b'<p>The search thumbnail is absent from this page</p>'),
        page: ('text/html', f'<script type="application/ld+json">{declared}</script>'.encode()),
        media: ('image/jpeg', path.read_bytes()),
    })
    calls = []
    def reverse(images, *, provider):
        calls.append(provider)
        available = provider == 'lens' or yandex_available
        row = {'title': 'Example', 'url': page if provider == 'lens' else copy, 'thumbnail': media}
        status = 'found' if available else 'unavailable'
        return {sha: SearchResult(status, [row] if available else [], [{'provider': provider, 'status': status}], provider)
                for sha in images}
    monkeypatch.setattr(rights, 'search_previews', reverse)
    result = rights.review_images(ex, 'commercial', True, False, previews)
    assert calls == ['yandex', 'lens']
    item, = result['items']
    assert item['source']['url'] == page
    assert item['rights']['action'] == 'credit'
    assert all(link['url'] != copy or link['verification'] != 'verified' for link in item['web_matches'])

    calls.clear()
    result = rights.review_images(ex, 'commercial', True, False, previews, reference=('ref.pptx', [page]))
    assert result['items'][0]['rights']['action'] == 'credit'
    assert calls == []


def test_filtered_candidates_remove_galleries_signin_and_tracking():
    from app.reverse_search import license_links
    values = [
        'https://sso.passport.yandex.ru/push',
        'https://ru.freepik.com/photos/forest/2',
        'https://example.org/category/images',
        'https://www.example.org/work/17?utm_source=index&id=5',
        'http://example.org/work/17/?id=5&gclid=test',
    ]
    ranked = license_links([{'url': url} for url in values])
    assert [item['url'] for item in ranked] == ['https://www.example.org/work/17?id=5']


def test_backiee_www_recoded_primary_photo_reaches_pdf(tmp_path, monkeypatch):
    from pypdf import PdfReader
    from app.report import render_pdf

    picture, path = raster(tmp_path)
    previews = {}
    ex = extract(path, path.name, previews=previews)
    page = 'https://www.backiee.com/wallpaper/photo/1234'
    media = 'https://www.backiee.com/static/wallpapers/240x160/5678.jpg'
    converted = BytesIO()
    picture.resize((240, 160)).save(converted, 'JPEG', quality=60)
    install_pages(monkeypatch, {
        page: ('text/html', f'<meta property="og:image" content="{media}">'.encode()),
        media: ('image/jpeg', converted.getvalue()),
        web_images.BACKIEE_TERMS: ('text/html', b'<p>Personal non-commercial use only.</p><p>Commercial use requires prior consent from the artist.</p>'),
    })
    review = rights.review_images(ex, 'commercial', True, False, report_previews=previews,
                                  reference=('reference.pptx', [page]), use_cache=False)
    item, = review['items']
    assert item['source']['match_kind'] == 'transformed'
    assert item['rights']['category'] == 'backiee_personal'
    pdf = PdfReader(BytesIO(render_pdf({'filename': 'sample.jpg', 'result': {'image_review': review}})))
    assert 'разрешение правообладателя' in pdf.pages[0].extract_text().replace('\n', ' ')
    links = [a.get_object()['/A']['/URI'] for a in pdf.pages[0]['/Annots']]
    assert links == [page, web_images.BACKIEE_TERMS]


def test_gzip_is_decompressed_with_an_output_limit():
    import gzip

    data = gzip.compress(b'x' * 400)
    response = public_web._response(200, {'content-encoding': 'gzip'}, [data], monotonic() + 5, 410)
    assert response[1] == b'x' * 400
    with pytest.raises(FetchError, match='размер'):
        public_web._response(200, {'content-encoding': 'gzip'}, [data], monotonic() + 5, 100)


def test_source_chain_follows_reprint_and_canonical_with_cycle(tmp_path, monkeypatch):
    _, path = raster(tmp_path)
    previews = {}
    ex = extract(path, path.name, previews=previews)
    photo = 'https://archive.example.org/coast.jpg'
    copy = 'https://journal.example.org/reprint'
    intermediary = 'https://journal.example.org/credit'
    original = 'https://archive.example.org/original'
    html = '<script type="application/ld+json">' + json.dumps({
        '@type': 'ImageObject', 'contentUrl': photo, 'license': 'https://creativecommons.org/publicdomain/zero/1.0/',
        'creator': {'name': 'Archive'}, 'isBasedOn': copy,
    }) + '</script>'
    install_pages(monkeypatch, {
        copy: ('text/html', f'<img src="{photo}"><a href="/credit">Original image</a>'.encode()),
        intermediary: ('text/html', f'<link rel="canonical" href="{original}">'.encode()),
        original: ('text/html', html.encode()), photo: ('image/jpeg', path.read_bytes()),
    })
    item, = rights.review_images(ex, 'commercial', True, False, report_previews=previews,
                                 reference=('known copy', [copy]), use_cache=False)['items']
    assert item['source_url'] == original
    assert item['rights']['category'] == 'cc0'


def test_openverse_only_supplies_a_candidate_needing_image_verification(tmp_path, monkeypatch):
    _, path = raster(tmp_path)
    previews = {}
    ex = extract(path, 'Alpine valley photo.jpg', previews=previews)
    photo = 'https://archive.example.org/photo.jpg'
    original = 'https://archive.example.org/photo-record'
    install_pages(monkeypatch, {
        original: ('text/html', f'<img src="{photo}">'.encode()), photo: ('image/jpeg', path.read_bytes()),
    })
    monkeypatch.setattr(rights, 'catalog_adapters', lambda: {
        'Openverse': lambda *_: [{'url': original, 'title': 'Alpine valley', 'license': 'cc0'}],
    })
    item, = rights.review_images(ex, 'commercial', True, False, report_previews=previews, use_cache=False)['items']
    assert item['diagnostics']['catalogs'][0]['candidates'] == 1
    assert item['source'] is None
    assert item['rights']['category'] == 'unknown'
