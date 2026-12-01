from io import BytesIO

from PIL import Image
import pytest

from app import watermark


@pytest.mark.parametrize(('text', 'number'), [
    ('РИА Новости 9358724', '9358724'),
    ('РИА НОВОСТИ\nАлексей Филиппов #9337210', '9337210'),
    ('37,554,510 ФОТОБАНК ЛОРИ', '37554510'),
    ('Лори 0038202362', '38202362'),
])
def test_catalog_watermark_supports_leading_trailing_and_split_ids(text, number):
    assert [row['id'] for row in watermark.clue_hints(text) if row['kind'] == 'asset_id'] == [number]


def test_recognition_preserves_language_gap_and_extracts_search_clues(monkeypatch):
    monkeypatch.setattr(watermark.shutil, 'which', lambda _: 'tesseract')
    monkeypatch.setattr(watermark, '_languages', lambda *_: {'eng'})
    monkeypatch.setattr(watermark, '_ocr_lines', lambda *_: [
        ('iStock ID 1234567', 91), ('Photo by Anna Smith', 80), ('image.example.org', 72),
    ])
    picture = BytesIO()
    Image.new('RGB', (600, 200), 'orange').save(picture, 'PNG')
    outcome = watermark.recognize_watermark(picture.getvalue())
    assert outcome['status'] == 'found' and outcome['missing'] == ['rus']
    assert outcome['hints'][0] == {'kind': 'asset_id', 'value': 'iStock 1234567', 'id': '1234567',
                                   'provider': 'iStock', 'confidence': 91}
    assert {row['value'] for row in outcome['hints']} >= {'Anna Smith', 'image.example.org'}


def test_recognition_distinguishes_unavailable_from_unhelpful_text(monkeypatch):
    picture = BytesIO()
    Image.new('RGB', (160, 120), 'blue').save(picture, 'PNG')
    monkeypatch.setattr(watermark.shutil, 'which', lambda _: None)
    assert watermark.recognize_watermark(picture.getvalue())['status'] == 'unavailable'
    monkeypatch.setattr(watermark.shutil, 'which', lambda _: 'tesseract')
    monkeypatch.setattr(watermark, '_languages', lambda *_: {'eng', 'rus'})
    monkeypatch.setattr(watermark, '_ocr_lines', lambda *_: [('No useful words', 99)])
    assert watermark.recognize_watermark(picture.getvalue())['status'] == 'no_useful_hints'
    monkeypatch.setattr(watermark, '_ocr_lines', lambda *_: [])
    assert watermark.recognize_watermark(picture.getvalue())['status'] == 'no_text'
