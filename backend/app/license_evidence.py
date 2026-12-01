"""Extract terms for a particular image from public pages and image metadata."""

import json
import re
import shutil
import subprocess
from collections import defaultdict, deque
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import unquote, urljoin, urlsplit

import extruct
from lxml import etree, html

from .config import DEFAULT_EXIFTOOL_PATH, settings
from .evidence import PlainText, _license, _plain
from .media_metadata import metadata_hints
from .public_web import FetchError, fetch, public_url
from .stock_sources import catalog_conditions

FREEPIK_TERMS = 'https://www.freepik.com/legal/terms-of-use'
UNSPLASH_TERMS = 'https://unsplash.com/license'
PEXELS_TERMS = 'https://www.pexels.com/license/'
PIXABAY_TERMS = 'https://pixabay.com/service/license-summary/'
MAX_HTML = 1_500_000
SOURCE_NAMES = {'json-ld': 'JSON-LD на сайте', 'microdata': 'Microdata на сайте'}
READ_ERRORS = (OSError, ValueError, SyntaxError)


class MetadataReadError(ValueError):
    pass


def host_matches(host, domain):
    return bool(host and (host == domain or host.endswith('.' + domain)))


def unsplash_id(url):
    page = urlsplit(url)
    match = re.fullmatch(r'/photos/(?:(?:[^/]+)-)?([A-Za-z0-9_-]{11})/?', page.path)
    return match[1] if page.hostname in {'unsplash.com', 'www.unsplash.com'} and match else None


def field_url(value):
    if isinstance(value, dict):
        value = value.get('@id') or value.get('url')
    return value if isinstance(value, str) and len(value) <= 2048 else ''


def _name(value):
    if isinstance(value, list):
        return ', '.join(filter(None, (_name(item) for item in value[:3] if isinstance(item, (dict, str)))))[:200]
    if isinstance(value, dict):
        properties = value.get('properties')
        value = (properties.get('name') if isinstance(properties, dict)
                 else value.get('name') or value.get('x-default') or value.get('ru-RU') or value.get('en-US'))
    return _plain(value, 200)


def _image_urls(value, base):
    values = value if isinstance(value, list) else [value]
    urls = []
    for item in values[:12]:
        if isinstance(item, dict):
            if isinstance(item.get('properties'), dict):
                item = item['properties']
            item = item.get('contentUrl') or item.get('url') or item.get('@id')
        raw = field_url(item)
        if raw and (url := public_url(urljoin(base, raw))) and url != base:
            urls.append(url)
    return urls


def page_declarations(data, page_url, *, source_links=None):
    """Index declarations by the media URL named within each record."""
    by_image = defaultdict(list)
    try:
        records = extruct.extract(data[:MAX_HTML], base_url=page_url, syntaxes=list(SOURCE_NAMES), errors='ignore')
    except (ValueError, TypeError, UnicodeError, etree.Error, RecursionError):
        return by_image, ''
    queue = deque((syntax, value) for syntax in SOURCE_NAMES for value in records.get(syntax, [])[:60])
    original = ''
    for _ in range(220):
        if not queue:
            break
        syntax, node = queue.popleft()
        if isinstance(node, list):
            queue.extend((syntax, item) for item in node[:24])
            continue
        if not isinstance(node, dict):
            continue
        properties = node.get('properties') if syntax == 'microdata' else node
        if not isinstance(properties, dict):
            continue
        types = node.get('type') if syntax == 'microdata' else node.get('@type')
        types = types if isinstance(types, list) else [types]
        kinds = {kind.rsplit('/', 1)[-1] for kind in types if isinstance(kind, str)}
        if kinds.intersection({'ImageObject', 'CreativeWork'}):
            images = _image_urls(properties.get('contentUrl') or properties.get('image'), page_url)
            if 'ImageObject' in kinds and not images:
                images = _image_urls(properties.get('url'), page_url)
            if 'CreativeWork' not in kinds or len(set(images)) == 1:
                for url in dict.fromkeys(images):
                    by_image[url].append((SOURCE_NAMES[syntax], properties))
        for field in ('isBasedOn', 'source', 'mainEntityOfPage'):
            values = properties.get(field) or []
            values = values if isinstance(values, list) else [values]
            for value in values[:4]:
                if address := field_url(value):
                    if field == 'isBasedOn' and not original:
                        original = address
                    if source_links is not None and len(source_links) < 10:
                        source_links.append(address)
        queue.extend((syntax, properties[key]) for key in ('@graph', 'image', 'mainEntity',
                                                           'associatedMedia', 'primaryImageOfPage')
                     if key in properties)
    return by_image, original


def _recognized(url):
    licence = _license({'extmetadata': {'LicenseUrl': {'value': url}}})
    return licence if licence.get('kind') else {}


def _licensed_text(text):
    # Match explicit statements with a definite scope. A bare keyword cannot grant rights.
    for pattern, kind in ((r'^(?:license[d]? under\s+)?(?:creative commons\s+)?CC[ -]?0(?:\s+1\.0)?[.!]?$', 'cc0'),
                          (r'^(?:license[d]? under\s+)?CC\s+(BY(?:-NC)?(?:-SA|-ND)?)\s+([1-4]\.\d)[.!]?$', 'cc')):
        match = re.fullmatch(pattern, text.strip(), re.I)
        if match:
            url = ('https://creativecommons.org/publicdomain/zero/1.0/' if kind == 'cc0'
                   else f'https://creativecommons.org/licenses/{match[1].lower()}/{match[2]}/')
            return _recognized(url)
    return {}


def _page_result(declarations, page_url):
    findings = {}
    note = {}
    for source, row in declarations:
        raw = row.get('license')
        if isinstance(raw, list):
            if len(raw) != 1:
                continue
            raw = raw[0]
        address = field_url(raw)
        url = public_url(urljoin(page_url, address)) if address.startswith(('http:', 'https:', '/', './', '../')) else None
        notice = _plain(row.get('copyrightNotice'), 300)
        licence = _recognized(url) if url else _licensed_text(address or notice)
        author = _name(row.get('creator') or row.get('author'))
        holder = _name(row.get('copyrightHolder'))
        if notice or address:
            note = {'source': source, 'notice': notice or _plain(address, 250), 'url': url or ''}
        if licence.get('kind'):
            findings[licence['kind'], licence.get('url'), author, holder] = {
                'source': source, 'license': licence, 'author': author, 'notice': notice, 'url': licence['url'],
                **({'rights_holder': holder} if holder else {}),
            }
    if len(findings) == 1:
        return next(iter(findings.values()))
    if len(findings) > 1:
        return {'source': next(iter(findings.values()))['source'], 'conflict': True,
                'notice': 'На странице указаны разные лицензии или авторы изображения.'}
    return note


def _exiftool_executable():
    default = DEFAULT_EXIFTOOL_PATH if DEFAULT_EXIFTOOL_PATH and Path(DEFAULT_EXIFTOOL_PATH).is_absolute() else None
    for path in (settings.exiftool_path.strip(), default, 'exiftool'):
        if path and (executable := shutil.which(path)):
            return executable
    return None


def _image_metadata(data, image_url, deadline, executable, *, strict=False):
    remaining = deadline - monotonic()
    if remaining <= 0:
        if strict:
            raise MetadataReadError('timeout')
        return {}
    suffix = Path(urlsplit(image_url).path).suffix.lower()
    suffix = suffix if suffix in {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif'} else '.jpg'
    try:
        with TemporaryDirectory(prefix='tracemuse-exif-') as directory:
            image = Path(directory) / f'image{suffix}'
            image.write_bytes(data)
            response = subprocess.run(
                [executable, '-json', '-struct', '-XMP-dc:Rights', '-XMP-xmpRights:WebStatement', '-IPTC:CopyrightNotice',
                 '-XMP-dc:Creator', '-EXIF:Artist', '-EXIF:Copyright', '-IPTC:By-line', '-IPTC:Credit', '-IPTC:Source',
                 '-XMP-dc:Title', '-XMP-dc:Description', '-EXIF:ImageDescription', '-XMP-cc:License', '-XMP-dc:Source',
                 '-XMP-xmpRights:UsageTerms', '-XMP-plus:Licensor', '-XMP-plus:ImageSupplier',
                 '-XMP-plus:ImageSupplierImageID', '-XMP-xmp:Identifier', '-XMP-xmpMM:DocumentID',
                 '-IPTC:ObjectName', '-IPTC:Caption-Abstract', '-IPTC:OriginalTransmissionReference', str(image)],
                capture_output=True, check=True,
                timeout=min(3, remaining),
            )
        if len(response.stdout) > 512_000:
            raise MetadataReadError('output_limit')
        payload = json.loads(response.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if strict:
            raise MetadataReadError('timeout' if isinstance(exc, subprocess.TimeoutExpired) else 'read_failed') from exc
        return {}
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
        if strict:
            raise MetadataReadError('invalid_response')
        return {}
    return {key: value for key, value in payload[0].items() if key != 'SourceFile'}


def _rights_page(url, deadline, read):
    page = read(url, deadline, MAX_HTML)
    if not _same_publisher(url, page.url):
        return {}, ''
    parser = PlainText()
    parser.feed(page.data.decode('utf-8', errors='replace'))
    parser.close()
    text = ' '.join(' '.join(parser.parts).split())
    lower = text.lower()
    if re.search(r'\b(?:no commercial use|commercial use (?:is )?(?:not allowed|not permitted|prohibited))\b', lower):
        return {'kind': 'custom_noncommercial', 'name': 'Только некоммерческое использование',
                'url': page.url, 'commercial_allowed': False, 'restrictions': []}, _plain(text, 300)
    if not re.search(r'\b(?:non-commercial|editorial use only|except|prohibited|not permitted|not allowed)\b', lower):
        declared = _licensed_text(text)
        if not declared:
            statements = re.findall(
                r'\b(?:this (?:image|photo|photograph|work) is (?:licensed|released) under)\s+'
                r'((?:creative commons\s+)?CC(?:[ -]?0(?:\s+1\.0)?|\s+BY(?:-NC)?(?:-SA|-ND)?\s+[1-4]\.\d))\b',
                text, re.I,
            )
            licences = {licence['url']: licence for item in statements if (licence := _licensed_text(item))}
            if len(licences) == 1:
                declared = next(iter(licences.values()))
            elif licences:
                return {}, _plain(text, 300)
        if declared:
            return declared, _plain(text, 300)
        allowed = re.search(r'\bthis (?:image|photo|photograph|work) (?:is free for commercial use|may be used commercially)\b', lower)
        no_credit = re.search(r'\b(?:no attribution required|attribution is not required)\b', lower)
        credit = re.search(r'\b(?:attribution (?:is )?required|must provide attribution)\b', lower)
        if allowed and bool(no_credit) != bool(credit):
            return {'kind': 'custom_public', 'name': 'Коммерческое использование разрешено', 'url': page.url,
                    'commercial_allowed': True, 'attribution_required': not bool(no_credit), 'restrictions': [],
                    'derivatives_distribution_allowed': False,
                    'usage_note': 'Условия взяты со страницы прав, указанной в метаданных изображения.'}, _plain(text, 300)
    return {}, _plain(text, 300)


def _same_publisher(left, right):
    a, b = urlsplit(left), urlsplit(right)
    return bool(a.hostname and b.hostname and a.hostname.removeprefix('www.') == b.hostname.removeprefix('www.')
                and (a.scheme != 'https' or b.scheme == 'https'))


def _metadata_result(metadata, page_url, image_url, *, bound, deadline, read):
    statement = public_url(field_url(metadata.get('WebStatement')))
    notice = _name(metadata.get('Rights') or metadata.get('CopyrightNotice') or metadata.get('Copyright'))
    author = _name(metadata.get('Creator') or metadata.get('By-line') or metadata.get('Artist'))
    raw = metadata.get('License') or []
    raw = raw if isinstance(raw, list) else [raw]
    clues = metadata_hints(metadata)
    provenance = {key: value for key, value in clues.items() if value}
    result = {'metadata_hints': provenance} if provenance else {}
    if not (statement or notice or raw):
        return result
    result.update(source='ExifTool · IPTC/XMP', url=statement or '', notice=notice)
    if not bound or not _same_publisher(page_url, image_url):
        return result | {'rejection': 'metadata_unbound'}
    matches = {}
    for value in raw[:12]:
        value = field_url(value)
        if licence := _recognized(value) or _licensed_text(value):
            matches[licence['url']] = licence
    if statement and _same_publisher(image_url, statement):
        try:
            licence, terms = _rights_page(statement, deadline, read)
            result['notice'] = notice or terms
            if licence:
                matches[licence['url']] = licence
        except READ_ERRORS:
            pass
    if len(matches) > 1:
        return result | {'conflict': True, 'notice': 'Лицензионные сведения IPTC/XMP противоречат друг другу.'}
    if matches:
        licence = next(iter(matches.values()))
        result.update(license=licence, url=statement or licence['url'], author=author)
    return result


def _commons_section(data, url):
    try:
        page = html.fromstring(data)
    except (ValueError, etree.Error):
        return {}
    headings = page.xpath('//*[@id="Licensing"]')
    if not headings:
        return {}
    node = headings[0]
    if node.tag == 'span' and node.getparent() is not None:
        node = node.getparent()
    if node.getparent() is not None and 'mw-heading' in (node.getparent().get('class') or '').split():
        node = node.getparent()
    paragraphs = []
    licences = {}
    for sibling in node.itersiblings():
        if not isinstance(sibling.tag, str):
            continue
        if sibling.tag in {'h1', 'h2', 'h3'} or 'mw-heading' in (sibling.get('class') or '').split():
            break
        paragraphs.append(sibling.text_content())
        for link in sibling.xpath('.//a/@href')[:60]:
            licence = _recognized(urljoin(url, link))
            if licence.get('kind'):
                licences[licence['kind'], licence['url']] = licence
        if len(paragraphs) >= 8:
            break
    text = _plain(' '.join(paragraphs), 360)
    result = {'source': 'Wikimedia Commons', 'url': url + '#Licensing', 'notice': text} if text else {}
    if len(licences) == 1:
        licence = next(iter(licences.values()))
        authors = page.xpath('//*[@id="fileinfotpl_aut"]/following-sibling::td[1]')
        author = _plain(authors[0].text_content(), 180) if authors else ''
        result.update(license=licence, author=author)
    return result


def _bank_rule(page_url, image_url, *, image_primary, page_data, declarations):
    page, media = urlsplit(page_url), urlsplit(image_url)
    base = {'commercial_allowed': True, 'derivatives_distribution_allowed': True, 'restrictions': []}
    if host_matches(page.hostname, 'freepik.com') and host_matches(media.hostname, 'freepik.com'):
        paths = ('/free-photo/', '/free-vector/', '/free-psd/')
        asset = re.search(r'_(\d+)\.htm/?$', page.path)
        if (asset and page.path.startswith(paths) and media.path.startswith(paths)
                and re.search(rf'-{asset[1]}\.[a-z]+$', media.path, re.I)):
            author = next((name for _, row in declarations if (name := _name(row.get('creator') or row.get('author')))), '')
            return {'source': 'Правило Freepik', 'author': author, 'url': FREEPIK_TERMS,
                    'license': base | {'kind': 'freepik_attribution', 'name': 'Только с атрибуцией · Freepik License',
                                       'attribution_required': True, 'url': FREEPIK_TERMS,
                                       'usage_note': 'Скачайте материал по действующей лицензии Freepik и добавьте подпись, указанную в ней.'}}
    if image_primary and unsplash_id(page_url) and media.hostname == 'images.unsplash.com':
        try:
            document = html.fromstring(page_data or b'<html></html>')
            free_terms = any(
                link.get('href') in {'/license', UNSPLASH_TERMS}
                and 'free to use' in _plain(link.getparent().text_content(), 350).casefold()
                for link in document.xpath('//a[@href]')
            )
        except (ValueError, etree.Error):
            free_terms = False
        named = [row for _, row in declarations if urljoin(page_url, field_url(row.get('license'))) == UNSPLASH_TERMS]
        if free_terms or named:
            author = next((_name(row.get('creator') or row.get('author')) for row in named), '')
            return {'source': 'Unsplash', 'url': UNSPLASH_TERMS, 'author': author,
                    'license': base | {'kind': 'unsplash', 'name': 'Unsplash License',
                                         'attribution_required': False, 'url': UNSPLASH_TERMS,
                                         'usage_note': 'Продажа фото без существенной переработки и создание конкурирующей коллекции ограничены.'}}
    if page.hostname in {'www.pexels.com', 'pexels.com'} and media.hostname == 'images.pexels.com':
        item = re.fullmatch(r'/(?:[a-z-]+/)?photo/[^/]*?(\d+)/?', page.path)
        if item and media.path.startswith(f'/photos/{item[1]}/'):
            return {'source': 'Правило Pexels', 'url': PEXELS_TERMS,
                    'license': base | {'kind': 'pexels', 'name': 'Коммерческое использование разрешено · Pexels License',
                                       'attribution_required': False, 'url': PEXELS_TERMS,
                                       'usage_note': 'Лицензия Pexels допускает коммерческое использование с ограничениями площадки.'}}
    if page.hostname in {'pixabay.com', 'www.pixabay.com'} and media.hostname == 'cdn.pixabay.com':
        item = re.fullmatch(r'/(?:[a-z-]+/)?(?:photos|illustrations|vectors)/[^/]*?-(\d+)/?', page.path)
        if item and re.search(rf'-{item[1]}(?:_\d+)?\.[a-z]+$', media.path, re.I):
            return {'source': 'Pixabay', 'url': PIXABAY_TERMS,
                    'license': base | {'kind': 'pixabay', 'name': 'Pixabay Content License',
                                       'attribution_required': False, 'url': PIXABAY_TERMS,
                                       'usage_note': 'Перепродажа или распространение изображения отдельно ограничены. Для изображённых людей и товарных знаков могут действовать отдельные права.'}}
    return {}


def read_media_metadata(data, url, deadline, read):
    if not data or not (executable := _exiftool_executable()):
        return {}
    if (cache := getattr(read, 'media_metadata', None)) is not None:
        return cache(data, url, deadline, executable)
    return _image_metadata(data, url, min(deadline, monotonic() + 3), executable)


def extract_license(page_url, image_url, *, page_data=None, declarations=None, image_on_page=None,
                    deadline=None, read=fetch, image_data=None, image_primary=True, metadata=None):
    """Return the best available evidence for this media URL."""
    deadline = monotonic() + 12 if deadline is None else deadline
    page_url, image_url = public_url(page_url), public_url(image_url)
    if not page_url or not image_url:
        return {}
    if page_data is None and page_url != image_url:
        try:
            page = read(page_url, deadline, MAX_HTML)
        except READ_ERRORS as exc:
            return {'source': 'Ручная проверка', 'manual_review': True,
                    'notice': 'Требуется ручная проверка: доступ ограничен (HTTP 403).'} if 'HTTP 403' in str(exc) else {}
        page_url, page_data = page.url, page.data
    if declarations is None and page_data:
        index, _ = page_declarations(page_data, page_url)
        declarations = index.get(image_url, [])
    if image_on_page is None:
        image_on_page = bool(declarations or (page_data and image_url.encode('utf-8') in page_data))
    structured = _page_result(declarations or [], page_url)
    if metadata is None:
        try:
            data = image_data if image_data is not None else (
                read(image_url, deadline, settings.web_image_max_bytes).data if _exiftool_executable() else None)
            metadata = read_media_metadata(data, image_url, deadline, read)
        except READ_ERRORS:
            metadata = {}
    hints = {key: value for key, value in metadata_hints(metadata).items() if value}
    provenance = {'metadata_hints': hints} if hints else {}
    if structured.get('conflict'):
        return structured | provenance
    if image_on_page and (stock := catalog_conditions(page_url, image_url, page_data, declarations or [])):
        if structured.get('license'):
            return {'source': stock['source'], 'conflict': True,
                    'notice': 'Условия фотобанка и открытая лицензия на карточке различаются.'} | provenance
        return stock | provenance | {'author': next((name for _, row in declarations or []
                                        if (name := _name(row.get('creator') or row.get('author')))), stock['author'])}

    metadata_note = _metadata_result(metadata, page_url, image_url, bound=image_on_page and image_primary,
                                     deadline=deadline, read=read)
    if metadata_note.get('conflict'):
        return metadata_note
    if structured.get('license') and metadata_note.get('license'):
        if structured['license']['url'] != metadata_note['license']['url']:
            return {'source': structured['source'], 'conflict': True,
                    'notice': 'Лицензии на странице и в метаданных изображения различаются.'} | provenance
    if structured.get('license'):
        return structured | provenance

    if image_on_page and (rule := _bank_rule(page_url, image_url, image_primary=image_primary,
                                           page_data=page_data, declarations=declarations or [])):
        return rule | provenance
    parsed = urlsplit(page_url)
    filename = unquote(parsed.path).removeprefix('/wiki/File:').replace(' ', '_')
    media = urlsplit(image_url)
    commons_file = (media.hostname == 'upload.wikimedia.org'
                    and filename in unquote(media.path).split('/'))
    if (page_data and parsed.hostname == 'commons.wikimedia.org'
            and unquote(parsed.path).startswith('/wiki/File:') and (commons_file or image_primary)):
        if result := _commons_section(page_data, page_url):
            return result | provenance
    return metadata_note if metadata_note.get('license') else metadata_note | structured
