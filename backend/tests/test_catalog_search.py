import json
from io import BytesIO
from time import monotonic

from PIL import Image
from pydantic import SecretStr

from app import catalog_search, rights, stock_api
from app.config import settings
from app.extraction import extract
from app.public_web import PublicResponse


def test_cleveland_needs_declared_rights_and_same_catalog_image(tmp_path, monkeypatch):
    card = 'https://clevelandart.org/art/2001.1'
    preview = 'https://openaccess-cdn.clevelandart.org/2001.1/2001.1_web.jpg'
    good = {'accession_number': '2001.1', 'title': 'Test art', 'share_license_status': 'CC0',
            'url': card, 'images': {'web': {'url': preview}},
            'creators': [{'description': 'Example artist', 'role': 'artist'}]}
    rows = [good | {'share_license_status': 'Unknown'}, good | {'accession_number': '2002.1'}, good]
    monkeypatch.setattr(catalog_search, '_read', lambda *_: json.dumps({'data': rows}).encode())
    lead, = catalog_search.cleveland(None, monotonic() + 5, 'Test art')
    material = lead['official_material']
    assert material['author'] == 'Example artist'
    path = tmp_path / 'fixture.jpg'
    Image.new('RGB', (220, 140), 'orange').save(path)
    asset, = rights._assets(extract(path, path.name))
    different = BytesIO()
    Image.new('RGB', (220, 140), 'blue').save(different, 'JPEG')
    for data, expected in ((different.getvalue(), False), (path.read_bytes(), True)):
        state = rights._state()
        matched = rights._verify_catalog_material(
            asset, {}, state, material, monotonic() + 5,
            lambda url, *_: PublicResponse(url, 'image/jpeg', data),
        )
        assert matched is expected
        assert bool(state['materials']) is expected
        if expected:
            assert state['materials'][0]['license']['kind'] == 'cc0'


def test_adobe_id_uses_official_lookup_and_ignores_another_id(monkeypatch):
    monkeypatch.setattr(settings, 'adobe_stock_api_key', SecretStr('fixture-key'))
    artwork = {'id': 1234567, 'details_url': 'https://stock.adobe.com/images/fixture/1234567',
               'thumbnail_1000_url': 'https://as1.ftcdn.net/jpg/1000_F_1234567_preview.jpg',
               'title': 'Fixture', 'creator_name': 'Fixture Artist', 'is_editorial': True}

    def read(client, url, params, *_):
        assert client.headers['x-api-key'] == 'fixture-key'
        assert url == stock_api.ADOBE_LOOKUP and params['ids'] == '1234567'
        return json.dumps({'files': [artwork | {'id': 7654321}, artwork]}).encode()

    monkeypatch.setattr(stock_api, '_read', read)
    lead, = stock_api.adobe_stock(None, monotonic() + 5, 'Adobe Stock 1234567')
    assert lead['official_material']['license']['kind'] == 'editorial_only'
    assert lead['official_material']['license']['commercial_allowed'] is False


def test_searxng_only_supplies_public_leads(monkeypatch):
    monkeypatch.setattr(settings, 'searxng_url', 'http://127.0.0.1:8888')

    def read(_client, url, params, *_):
        assert url == 'http://127.0.0.1:8888/search' and params == {'q': 'photo credit', 'format': 'json'}
        return json.dumps({'results': [{'url': 'https://example.org/photography/123', 'title': 'Photo',
                                        'license': 'CC0', 'official_material': True},
                                       {'url': 'http://127.0.0.1/album'}]}).encode()

    monkeypatch.setattr(catalog_search, '_read', read)
    assert catalog_search.searxng(None, monotonic() + 4, 'photo credit') == [
        {'url': 'https://example.org/photography/123', 'title': 'Photo'},
    ]


def test_met_uses_current_search_and_binds_object_id_to_image(monkeypatch):
    def read(_client, url, params, *_):
        if url == catalog_search.MET_SEARCH:
            assert '/v1.1/search' in url and params['limit'] == 3
            data = {'objectIDs': [123, 124]}
        else:
            data = {'objectID': 123, 'isPublicDomain': True, 'objectURL': 'https://www.metmuseum.org/art/collection/search/123',
                    'primaryImageSmall': 'https://images.metmuseum.org/CRDImages/example/photo.jpg', 'title': 'Fixture'}
        return json.dumps(data).encode()

    monkeypatch.setattr(catalog_search, '_read', read)
    item, = catalog_search.met_museum(None, monotonic() + 3, 'Fixture')
    assert item['official_material']['asset_id'] == '123'
    assert item['official_material']['license']['kind'] == 'cc0'
