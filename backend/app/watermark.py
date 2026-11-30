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

from PIL import Image, ImageOps, UnidentifiedImageError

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
    'Лори': r'(?<!\w)(?:лори|lori)(?!\w)',
    'PressFoto': r'press\s*foto',
    'Photogenica': r'photo\s*genica|фотодженика',
    'Depositphotos': r'deposit\s*photos',
    'Freepik': r'free\s*pik',
    'Alamy': r'al[aа]my',
}
CREDIT = re.compile(r'(?:\bphoto(?:graph)?\s+by\s+|\b(?:photographer|автор|фото)\s*:\s*|©\s*)'
                    r'([^\W\d_]+(?:[ .\-’\'][^\W\d_]+){1,3})', re.I)
ID = re.compile(r'(?:\s|[-:#№])*(?:id\b|photo\s+id\b|код\b|арт\.?\b)?[\s:#№-]*(\d{4,16})\b', re.I)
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


def clue_hints(value):
    hints = [{'kind': 'domain', 'value': domain.casefold()} for domain in DOMAINS.findall(value)]
    for bank, pattern in STOCK_MARKS.items():
        if mark := re.search(pattern, value, re.I):
            if identifier := ID.match(value[mark.end():].strip()):
                hints.append({'kind': 'asset_id', 'value': f'{bank} {identifier[1]}', 'provider': bank, 'id': identifier[1]})
            else:
                hints.append({'kind': 'catalog', 'value': bank})
    for match in CREDIT.finditer(value):
        author = ' '.join(match[1].split())
        if not any(re.search(pattern, author, re.I) for pattern in STOCK_MARKS.values()):
            hints.append({'kind': 'author', 'value': author})
    return hints


def _ocr_lines(image, binary, language, deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    with BytesIO() as stream:
        image.save(stream, 'PNG')
        output = subprocess.run([binary, 'stdin', 'stdout', '-l', language, '--psm', '11', '-c', 'tessedit_create_tsv=1'],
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
    return [(' '.join(word for word, _ in words)[:180], round(sum(conf for _, conf in words) / len(words)))
            for words in lines.values()]


def _watermark_regions(image):
    width, height = image.size
    band_w, band_h = width // 5, height // 5
    boxes = [(0, 0, width, band_h), (0, height - band_h, width, height),
             (0, 0, band_w, height), (width - band_w, 0, width, height),
             (width // 4, height // 4, width * 3 // 4, height * 3 // 4)]
    regions = []
    for box in boxes:
        crop = ImageOps.autocontrast(image.crop(box), cutoff=1)
        scale = min(2, 1320 / crop.width, 900 / crop.height)
        crop = crop.resize((round(crop.width * scale), round(crop.height * scale)), Image.Resampling.LANCZOS)
        regions.append(crop)
    sheet = Image.new('L', (max(region.width for region in regions) + 24,
                            sum(region.height + 18 for region in regions) + 18), 255)
    top = 18
    for region in regions:
        sheet.paste(region, (12, top))
        top += region.height + 18
    return sheet


def recognize_watermark(data):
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
        deadline = monotonic() + settings.ocr_timeout_seconds
        try:
            with Image.open(BytesIO(data), formats=SAFE_IMAGE_DECODERS) as original:
                if original.width * original.height > 20_000_000 or min(original.size) < 64:
                    return readiness | {'status': 'image_outside_limits', 'hints': []}
                original.thumbnail((1200, 900))
                image = ImageOps.autocontrast(original.convert('L'), cutoff=1)
            language = '+'.join(readiness['languages'])
            lines = _ocr_lines(image, binary, language, min(deadline, monotonic() + 3))
            if not any(hint['kind'] == 'asset_id' for line, _ in lines for hint in clue_hints(line)):
                lines.extend(_ocr_lines(_watermark_regions(image), binary, language, deadline))
        except (UnidentifiedImageError, Image.DecompressionBombError):
            return readiness | {'status': 'unsupported_image', 'hints': []}
        except (OSError, ValueError, subprocess.SubprocessError):
            partial = True
    hints = {}
    for line, confidence in lines:
        for hint in clue_hints(line):
            key = hint['kind'], hint['value'].casefold()
            if key not in hints or confidence > hints[key]['confidence']:
                hints[key] = hint | {'confidence': confidence}
    ordered = sorted(hints.values(), key=lambda hint: (hint['kind'] != 'asset_id', -hint['confidence']))[:12]
    status = ('found' if ordered else 'no_useful_hints' if lines else 'no_text') if not partial else (
        'partial' if lines else 'error')
    return readiness | {'status': status, 'hints': ordered, 'partial': partial}
