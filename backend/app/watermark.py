"""Extract bounded, local search clues from visible credits and watermarks."""

import csv
import os
import re
import shutil
import subprocess
from functools import lru_cache
from io import BytesIO, StringIO
from threading import BoundedSemaphore
from time import monotonic

from PIL import Image, ImageChops, ImageFilter, ImageOps, UnidentifiedImageError

from .config import settings
from .extraction import SAFE_IMAGE_DECODERS

DOMAINS = re.compile(r'\b(?:www\.)?(?:[a-z0-9-]+\.)+(?:com|net|org|ru|su|io|me|info)\b', re.I)
STOCK_MARKS = {
    'iStock': r'i[\s-]*stock(?:photo)?',
    'Getty Images': r'getty\s*images',
    'Adobe Stock': r'adobe\s*stock',
    'Shutterstock': r'shutter\s*stock',
    'Reuters': r'reuters',
    'ТАСС': r'(?<!\w)(?:tass|тасс)(?!\w)',
    'РИА Новости': r'(?<!\w)(?:риа\s*(?:новости|медиабанк)?|ria\s*novosti)(?!\w)',
    'Лори': r'(?<!\w)(?:(?:фото[бе][ао][нh][кk]?[\s.–-]*)?лори|lori)(?!\w)',
    'PressFoto': r'press\s*foto',
    'Photogenica': r'photo\s*genica|фотодженика',
    'Depositphotos': r'deposit\s*photos',
    'Freepik': r'free\s*pik',
    'Alamy': r'al[aа]my',
}
CREDIT = re.compile(r'(?:\bphoto(?:graph)?\s+by\s+|\b(?:photographer|автор|фото)\s*:\s*|©\s*)'
                    r'([^\W\d_]+(?:[ .\-’\'][^\W\d_]+){1,3})', re.I)
ID = re.compile(r'(?<!\w)(?:[0-9]{1,3}(?:[ ,.\u00a0\u202f-][0-9]{3})+|[0-9]{4,16})(?!\w)')
TOOLS = BoundedSemaphore(2)


@lru_cache(maxsize=4)
def _languages(binary, tessdata):
    try:
        result = subprocess.run([binary, '--list-langs'], capture_output=True, timeout=3, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return frozenset(result.stdout.decode('utf-8', errors='replace').splitlines())


def ocr_readiness():
    binary = shutil.which(settings.tesseract_path.strip() or 'tesseract')
    if not binary:
        return {'status': 'unavailable', 'languages': [], 'missing': ['rus', 'eng']}
    languages = _languages(binary, os.environ.get('TESSDATA_PREFIX'))
    if languages is None:
        return {'status': 'error', 'languages': [], 'missing': []}
    available = [name for name in ('rus', 'eng') if name in languages]
    missing = [name for name in ('rus', 'eng') if name not in languages]
    return {'status': 'language_missing' if missing else 'ready', 'languages': available, 'missing': missing}


def normalize_asset_id(value):
    digits = re.sub(r'[^0-9]', '', value).lstrip('0')
    return digits if re.fullmatch(r'[1-9][0-9]{3,15}', digits) else None


def clue_hints(value):
    hints = [{'kind': 'domain', 'value': domain.casefold()} for domain in DOMAINS.findall(value)]
    marks = [(bank, mark) for bank, pattern in STOCK_MARKS.items() if (mark := re.search(pattern, value, re.I))]
    for bank, mark in marks:
        identifiers = set()
        if len(marks) == 1:
            for match in ID.finditer(value[max(0, mark.start() - 64):mark.end() + 64]):
                if identifier := normalize_asset_id(match[0]):
                    identifiers.add(identifier)
        if len(identifiers) == 1:
            identifier = identifiers.pop()
            hints.append({'kind': 'asset_id', 'value': f'{bank} {identifier}', 'provider': bank, 'id': identifier})
        else:
            hints.append({'kind': 'catalog', 'value': bank})
    for match in CREDIT.finditer(value):
        author = ' '.join(match[1].split())
        if not any(re.search(pattern, author, re.I) for pattern in STOCK_MARKS.values()):
            hints.append({'kind': 'author', 'value': author})
    return hints


def _ocr_lines(image, binary, language, deadline, psm=11):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    with BytesIO() as stream:
        image.save(stream, 'PNG')
        output = subprocess.run([binary, 'stdin', 'stdout', '-l', language, '--psm', str(psm), '-c', 'tessedit_create_tsv=1'],
                                input=stream.getvalue(), capture_output=True, timeout=remaining, check=True,
                                env=os.environ | {'OMP_THREAD_LIMIT': '1'})
    lines = {}
    for row in csv.DictReader(StringIO(output.stdout[:128_000].decode('utf-8', errors='replace')), delimiter='\t'):
        if not row.get('text') or not row.get('conf') or row['level'] != '5':
            continue
        try:
            confidence = float(row['conf'])
        except ValueError:
            continue
        if confidence >= 35:
            key = tuple(row[field] for field in ('block_num', 'par_num', 'line_num'))
            lines.setdefault(key, []).append((row['text'], confidence))
    results = []
    previous = None
    for key, words in lines.items():
        text = ' '.join(word for word, _ in words)[:180]
        confidence = round(sum(conf for _, conf in words) / len(words))
        results.append((text, confidence))
        if previous and previous[0][:2] == key[:2]:
            results.append((previous[1] + '\n' + text, min(previous[2], confidence)))
        previous = (key, text, confidence)
    return results


def _watermark_regions(image, *, extended):
    width, height = image.size
    band_w, band_h = width // 5, height // 5
    boxes = [(0, 0, width, band_h), (0, height - band_h, width, height),
             (0, 0, band_w, height), (width - band_w, 0, width, height),
             (width // 4, height // 4, width * 3 // 4, height * 3 // 4)]
    regions = []
    for index, box in enumerate(boxes):
        crop = ImageOps.autocontrast(image.crop(box), cutoff=1)
        if extended and index in {2, 3}:
            crop = crop.transpose(Image.Transpose.ROTATE_90 if index == 2 else Image.Transpose.ROTATE_270)
        scale = min(2, 1320 / crop.width, 900 / crop.height)
        crop = crop.resize((round(crop.width * scale), round(crop.height * scale)), Image.Resampling.LANCZOS)
        regions.append(crop)
    return _region_sheet(regions)


def _region_sheet(regions):
    sheet = Image.new('L', (max(region.width for region in regions) + 24,
                            sum(region.height + 18 for region in regions) + 18), 255)
    top = 18
    for region in regions:
        sheet.paste(region, (12, top))
        top += region.height + 18
    return sheet


def _fine_watermark_regions(image):
    width, height = image.size
    regions = []

    def add(crop, *, detail):
        plain = ImageOps.autocontrast(crop, cutoff=1)
        views = [plain]
        if detail:
            high = ImageChops.subtract(crop, crop.filter(ImageFilter.GaussianBlur(2)), offset=128)
            high = ImageOps.autocontrast(high, cutoff=2)
            views.extend((high, ImageOps.invert(high)))
        for view in views:
            scale = min(4, 1800 / view.width, 180 / view.height)
            regions.append(view.resize((max(1, round(view.width * scale)), max(1, round(view.height * scale))),
                                       Image.Resampling.LANCZOS))

    # Watermarks often repeat in horizontal bands or run vertically down a narrow edge.
    for middle in (height // 3, height * 2 // 3):
        for half_band in (max(8, round(height * 0.018)), max(12, round(height * 0.035))):
            add(image.crop((0, middle - half_band, width, middle + half_band)), detail=True)
    edge_width = max(24, width // 25)
    for x in (0, width - edge_width):
        for y in (0, height // 2):
            edge = image.crop((x, y, x + edge_width, y + height // 2))
            for rotation in (Image.Transpose.ROTATE_90, Image.Transpose.ROTATE_270):
                add(edge.transpose(rotation), detail=False)
    return _region_sheet(regions)


def recognize_watermark(data, *, extended=False):
    if not data:
        return {'status': 'no_image', 'hints': []}
    readiness = ocr_readiness()
    if not readiness['languages']:
        return readiness | {'hints': []}
    binary = shutil.which(settings.tesseract_path.strip() or 'tesseract')
    if not binary:
        return readiness | {'status': 'unavailable', 'hints': []}
    lines = []
    partial = False
    with TOOLS:
        deadline = monotonic() + (settings.ocr_extended_seconds if extended else settings.ocr_timeout_seconds)
        try:
            with Image.open(BytesIO(data), formats=SAFE_IMAGE_DECODERS) as original:
                if original.width * original.height > 20_000_000 or min(original.size) < 64:
                    return readiness | {'status': 'image_outside_limits', 'hints': []}
                original = ImageOps.exif_transpose(original).convert('L')
                if not extended:
                    original.thumbnail((1200, 900))
                image = ImageOps.autocontrast(original, cutoff=1)
            language = '+'.join(readiness['languages'])
            if extended:
                regions = _fine_watermark_regions(image)
                lines = _ocr_lines(regions, binary, language, min(deadline, monotonic() + 6), 11)
                lines.extend(_ocr_lines(regions, binary, language, min(deadline, monotonic() + 8), 6))
            else:
                lines = _ocr_lines(image, binary, language, min(deadline, monotonic() + 3))
            if not any(hint['kind'] == 'asset_id' for line, _ in lines for hint in clue_hints(line)):
                regions = _watermark_regions(image, extended=extended)
                lines.extend(_ocr_lines(regions, binary, language, deadline, 11))
        except (UnidentifiedImageError, Image.DecompressionBombError):
            return readiness | {'status': 'unsupported_image', 'hints': []}
        except (OSError, ValueError, subprocess.SubprocessError):
            partial = True
    hints = {}
    occurrences = {}
    for line, confidence in lines:
        for hint in clue_hints(line):
            key = hint['kind'], hint['value'].casefold()
            parts = [part for part in line.splitlines() if any(
                other['kind'] == hint['kind'] and other['value'].casefold() == key[1] for other in clue_hints(part)
            )]
            occurrences.setdefault(key, set()).update(parts or [line])
            if key not in hints or confidence > hints[key]['confidence']:
                hints[key] = hint | {'confidence': confidence}
    ordered = [hints[key] for key in sorted(hints, key=lambda key: (key[0] != 'asset_id',
               -len(occurrences[key]), -len(hints[key].get('id', '')), -hints[key]['confidence']))][:12]
    if extended:
        for hint in ordered:
            hint['support'] = len(occurrences[hint['kind'], hint['value'].casefold()])
    status = ('found' if ordered else 'no_useful_hints' if lines else 'no_text') if not partial else (
        'partial' if lines else 'error')
    return readiness | {'status': status, 'hints': ordered, 'partial': partial, 'mode': 'extended' if extended else 'fast'}
