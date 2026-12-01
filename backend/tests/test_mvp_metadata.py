from base64 import b64encode
from urllib.parse import quote

from app.media_metadata import metadata_hints, repair_mojibake
from app.photo_license import merge_material, merge_web_evidence
from app.stock_sources import card_from_clue, card_identity, catalog_conditions, media_identity


def test_ria_metadata_builds_card_from_iptc_object_name():
    hints = metadata_hints({'Credit': 'РИА Новости', 'ObjectName': 9358724, 'By-line': 'Алексей Никольский'})
    assert hints['source_leads'] == ['https://riamediabank.ru/media/9358724.html']
    assert hints['author_hint'] == 'Алексей Никольский'
    alternate = metadata_hints({'Credit': 'РИА Новости', 'Source': 'Лори', 'Title': '1234567'})
    assert not alternate['source_leads']
    nested = metadata_hints({'Licensor': [{'LicensorName': 'Shutterstock', 'LicensorURL':
                                         'https://www.shutterstock.com/image-photo/50288164'}]})
    assert nested['source_leads'] == ['https://www.shutterstock.com/image-photo/50288164']


def test_ria_preview_binds_watermark_and_card_identifiers():
    number = '9337210'
    token = b64encode(f'Алексей Филиппов #{number}'.encode()).decode()
    assert '/' in token
    preview = (f'/images/vol8/media/original/0/933/72/000{number}_0:0:0:0_1400x1000_80_9_1_'
               f'{token}_75:89_{number}-rus_ria-{number}-preview_tp5szv_' + 'a' * 32 + '.jpg')
    url = 'https://img.riamediabank.ru' + quote(preview, safe='/')
    url = url.replace(quote(token, safe='/'), quote(token, safe=''))
    identity = ('ria', number)
    assert media_identity(url) == identity
    assert card_identity('https://riamediabank.ru/media/9337210.html') == identity
    assert media_identity(url.replace('rus_ria-9337210-', 'rus_ria-9337211-')) is None
    assert media_identity(url.replace('img.riamediabank.ru', 'img.riamediabank.ru:444')) is None
    assert media_identity(url.replace('img.riamediabank.ru', 'img.riamediabank.ru.test')) is None


def test_stronger_match_preserves_same_source_leads_and_conflicts():
    old = {'match_kind': 'transformed', 'media_url': 'https://example.org/a.jpg',
           'license': {'kind': 'cc_by'}, 'source_leads': ['https://example.org/a']}
    new = old | {'match_kind': 'bytes', 'source_leads': []}
    assert merge_material(old, new)['match_kind'] == 'bytes'
    assert merge_material(new, old)['match_kind'] == 'bytes'
    assert merge_web_evidence(old, new)['source_leads'] == old['source_leads']
    assert merge_material(new, old | {'license': {'kind': 'cc0'}})['license_conflict']
    assert merge_web_evidence(old | {'match_kind': 'similar'}, new)['match_kind'] == 'bytes'


def test_mojibake_is_repaired_without_damaging_the_rest():
    damaged = 'Фотобанк Лори'.encode('utf-8').decode('cp1252', errors='replace')
    expected = 'Авторы / Фотобанк Лори / Émilie https://lori.ru/1608469'
    raw = f'Авторы / {damaged} / Émilie https://lori.ru/1608469'
    assert repair_mojibake(raw) == expected
    assert repair_mojibake(expected) == expected
    assert repair_mojibake('Åãîð Àëååâ/ÒÀÑÑ') == 'Егор Алеев/ТАСС'
    assert repair_mojibake('François, Émilie') == 'François, Émilie'


def test_lori_editorial_policy_requires_official_bound_preview():
    card = 'https://lori.ru/6789123'
    image = 'https://prv2.lori-images.net/forest-006789123-preview.jpg'
    document = ('<title>Редакционное фото 6789123, фотограф Тестовый Автор / Фотобанк Лори</title>'
                '<section>Лицензии для этого изображения</section>').encode()
    evidence = catalog_conditions(card, image, document, [])
    assert evidence['license']['kind'] == 'editorial_only' and evidence['asset_id'] == '6789123'
    assert evidence['author'] == 'Тестовый Автор'
    assert not catalog_conditions(card, image.replace('6789123', '6789124'), document, [])
    assert not catalog_conditions(card, image.replace('prv2.lori-images.net', 'example.com'), document, [])
    assert not catalog_conditions(card, image, b'<html>No material-specific conditions</html>', [])


def test_adobe_short_link_and_matching_cdn_identify_one_asset():
    url = card_from_clue('Adobe Stock', '6789123')
    assert url == 'https://stock.adobe.com/6789123'
    canonical = 'https://stock.adobe.com/images/forest/6789123'
    image = 'https://t3.ftcdn.net/jpg/01/01/01/01/240_F_6789123_preview.jpg'
    assert card_identity(url) == card_identity(canonical) == media_identity(image)
    page = (b'<a data-t="details-contributor-link">Test Photographer</a>'
            b'<span data-t="details-panel-license-type-text">Enhanced</span>')
    evidence = catalog_conditions(canonical, image, page, [])
    assert evidence['license']['kind'] == 'paid_license_required' and evidence['license_types'] == ['Enhanced']
    assert evidence['author'] == 'Test Photographer'
    assert not catalog_conditions(canonical, image.replace('6789123', '6789124'), page, [])
