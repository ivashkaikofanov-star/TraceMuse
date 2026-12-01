"""User-facing PDF, using the same cards as the browser."""

import base64
import binascii
import re
from io import BytesIO
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape, quoteattr

from PIL import Image
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image as PDFImage
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer

from .image_report import image_cards

ASSETS = Path(__file__).with_name('assets')
CONTOUR = ASSETS / 'contour.webp'
FONT = 'TraceMuseSans'
BOLD = 'TraceMuseSansBold'
FONT_LOCK = Lock()
BACKGROUND = colors.HexColor('#111110')
ACCENT = colors.HexColor('#f18a58')
TEXT = colors.HexColor('#f6f3f0')
MUTED = colors.HexColor('#d0c8c1')
CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff\ufffe\uffff]')


def _register_fonts() -> None:
    with FONT_LOCK:
        if FONT not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(FONT, str(ASSETS / 'DejaVuSans.ttf')))
            pdfmetrics.registerFont(TTFont(BOLD, str(ASSETS / 'DejaVuSans-Bold.ttf')))
            pdfmetrics.registerFontFamily(FONT, normal=FONT, bold=BOLD)


def _text(value: object) -> str:
    return escape(CONTROL.sub(' ', str(value)))


def _photo(encoded: str | None, width: float):
    if not isinstance(encoded, str) or len(encoded) > 1_400_000:
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
        if not data.startswith(b'\xff\xd8'):
            return None
        image = PDFImage(BytesIO(data))
        maximum_height = 280 if image.imageHeight > image.imageWidth else 252
        scale = min(width / image.imageWidth, maximum_height / image.imageHeight)
        image.drawWidth = image.imageWidth * scale
        image.drawHeight = image.imageHeight * scale
        image.hAlign = 'CENTER'
        return image
    except (binascii.Error, OSError, ValueError, ZeroDivisionError):
        return None


def _brand(canvas, x: float, y: float):
    canvas.setFillColor(colors.HexColor('#41281d'))
    canvas.roundRect(x, y - 5, 24, 24, 4, fill=1, stroke=0)
    canvas.setStrokeColor(ACCENT)
    canvas.setLineWidth(1)
    path = canvas.beginPath()
    path.moveTo(x + 7, y + 7)
    path.lineTo(x + 7, y + 14)
    path.lineTo(x + 14, y + 14)
    path.lineTo(x + 18, y + 10)
    path.lineTo(x + 18, y)
    path.lineTo(x + 9, y)
    canvas.drawPath(path)
    canvas.line(x + 14, y + 14, x + 14, y + 10)
    canvas.line(x + 14, y + 10, x + 18, y + 10)
    canvas.circle(x + 10.5, y + 7, 2.4, fill=0)
    canvas.line(x + 12, y + 5.2, x + 14, y + 3)
    canvas.setFont(BOLD, 13)
    canvas.setFillColor(TEXT)
    canvas.drawString(x + 31, y + 2, 'Trace')
    canvas.setFillColor(ACCENT)
    canvas.drawString(x + 31 + pdfmetrics.stringWidth('Trace', BOLD, 13), y + 2, 'Muse')


def render_pdf(audit: dict | list[dict], *, errors: list[dict] | None = None) -> bytes:
    _register_fonts()
    body = ParagraphStyle('Body', fontName=FONT, fontSize=10, leading=15, textColor=TEXT, spaceAfter=5)
    title = ParagraphStyle('Title', parent=body, fontName=BOLD, fontSize=21, leading=27, spaceAfter=14)
    caption = ParagraphStyle('Caption', parent=body, alignment=TA_CENTER, fontSize=9, leading=13,
                             textColor=MUTED, spaceAfter=6)
    quiet = ParagraphStyle('Quiet', parent=body, fontSize=9, leading=13, textColor=MUTED)

    stream = BytesIO()
    doc = SimpleDocTemplate(stream, pagesize=A4, leftMargin=36, rightMargin=36, topMargin=34, bottomMargin=74,
                            title='TraceMuse', author='TraceMuse')
    content = [Spacer(1, 43)]
    width, height = A4
    with Image.open(CONTOUR) as contour:
        background = contour.convert('RGB').resize((1000, 180))
        background = Image.blend(Image.new('RGB', background.size, '#111110'), background, 0.66)
        decoration = ImageReader(background)

    def page(canvas, document):
        canvas.setFillColor(BACKGROUND)
        canvas.rect(-1, -1, width + 2, height + 2, fill=1, stroke=0)
        canvas.drawImage(decoration, 0, 0, width, 68)
        if document.page == 1:
            _brand(canvas, 36, height - 52)

    for entry in audit if isinstance(audit, list) else [audit]:
        filename = str(entry.get('filename') or 'Материал')
        stem = Path(filename).stem or filename
        heading = Paragraph(_text(stem), title)
        review = (entry.get('result') or {}).get('image_review') or {}
        cards = image_cards(review)
        if not cards:
            content.append(KeepTogether([heading, Paragraph('Изображения не найдены.', body), Spacer(1, 14)]))
            continue
        for index, card in enumerate(cards):
            section = [heading] if index == 0 else []
            if image := _photo(card['image'], doc.width - 12):
                section.extend([image, Spacer(1, 5)])
            if card['locations']:
                section.append(Paragraph(_text(' / '.join(card['locations'])), caption))
            if card['status'] == 'failed':
                section.append(Paragraph('Поиск не удалось осуществить.', body))
            elif card['status'] == 'not_found':
                section.append(Paragraph('<b>Совпадение не найдено.</b>', body))
                section.append(Paragraph('<b>Источник лицензии:</b> Не найден.', quiet))
                if (card.get('source_check') or {}).get('status') == 'possible':
                    section.append(Paragraph('На указанной странице найдено похожее изображение. Нужна сверка.', body))
            elif card['status'] in {'matched_unknown', 'metadata_hint', 'partial'}:
                section.append(Paragraph(f'<font color="#f18a58"><b>{_text(card["headline"])}</b></font>', body))
                for key, label in (('source_url', 'Источник совпадения'), ('media_url', 'Совпавшее изображение'),
                                   ('candidate_url', 'Карточка материала для проверки'), ('agreement_url', 'Общее соглашение площадки')):
                    if link := card.get(key):
                        link_caption = card.get('source_name', label) if key in {'source_url', 'media_url'} else label
                        section.append(Paragraph(f'<b>{label}:</b> <link href={quoteattr(link)} color="#f18a58">'
                                                 f'<u>{_text(link_caption)}</u></link>', body))
                for key, label in (('asset_id', 'Материал'), ('match_label', 'Совпадение'),
                                   ('author_hint', 'Сведения об авторе'), ('copyright_notice', 'Уведомление о правах'),
                                   ('explanation', 'Пояснение'), ('action', 'Действие')):
                    if value := card.get(key):
                        origin = f' ({_text(card["author_origin"])})' if key == 'author_hint' and card.get('author_origin') else ''
                        section.append(Paragraph(f'<b>{label}:</b> {_text(value)}{origin}', body))
            elif card['status'] in {'keep', 'credit', 'restricted'}:
                url = quoteattr(card['source_url'])
                label = _text(card['source_name'])
                section.extend([
                    Paragraph(f'<b>Источник лицензии:</b> <link href={url} color="#f18a58"><u>{label}</u></link>', body),
                    Paragraph(f'<b>Тип лицензии:</b> {_text(card["license"])}', body),
                    Paragraph(f'<b>Пояснение:</b> {_text(card["explanation"])}', body),
                    Paragraph(f'<b>Действие:</b> {_text(card["action"])}', body),
                ])
                if terms := card.get('license_url'):
                    section.append(Paragraph(f'<link href={quoteattr(terms)} color="#f18a58"><u>Условия использования</u></link>', body))
                if author := card.get('author'):
                    section.append(Paragraph(f'<b>Автор:</b> {_text(author)}', body))
                if credit := card.get('credit'):
                    section.append(Paragraph(_text(credit), quiet))
            section.append(Spacer(1, 14))
            content.append(KeepTogether(section))
    for error in errors or []:
        content.append(Paragraph(f'{_text(error["filename"])} · {_text(error["message"])}', quiet))
    doc.build(content, onFirstPage=page, onLaterPages=page)
    return stream.getvalue()
