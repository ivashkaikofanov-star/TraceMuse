"""Optional local OCR for URL watermarks. OCR results are search leads only."""

import re
import shutil
import subprocess
from io import BytesIO

from PIL import Image, ImageOps

from .config import settings

DOMAIN_MARK = re.compile(r'\b(?:www\.)?(?:[a-z0-9-]+\.)+(?:com|net|org|ru|su|io|me|info)\b', re.I)


def watermark_hints(data):
    binary = shutil.which(settings.tesseract_path.strip() or 'tesseract')
    if not binary or not data:
        return []
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > 20_000_000:
                return []
            image.thumbnail((1200, 900))
            width, height = image.size
            if min(width, height) < 100:
                return []
            edge = ImageOps.autocontrast(image.convert('L').crop((0, height * 87 // 100, width, height)))
            edge = edge.resize((width * 2, edge.height * 2), Image.Resampling.LANCZOS)
            stream = BytesIO()
            edge.save(stream, 'PNG')
        result = subprocess.run([binary, 'stdin', 'stdout', '--psm', '11'], input=stream.getvalue(),
                                capture_output=True, timeout=3, check=True)
    except (OSError, ValueError, subprocess.SubprocessError, Image.DecompressionBombError):
        return []
    return list(dict.fromkeys(value.casefold() for value in DOMAIN_MARK.findall(
        result.stdout[:4096].decode('utf-8', errors='replace')
    )))[:3]
