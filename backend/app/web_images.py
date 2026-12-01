"""Verify image matches and material-specific declarations on public websites."""

import re
from collections import defaultdict
from html import unescape
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
from pathlib import PurePosixPath
from time import monotonic
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from PIL import Image, ImageChops, ImageStat
from lxml import etree, html

from . import commons
from .config import settings
from .evidence import PlainText, _plain
from .extraction import MAX_PIXELS as MAX_LOCAL_PIXELS, SAFE_IMAGE_DECODERS, _xml, image_phash, pixel_hash
from .license_evidence import _name, extract_license, page_declarations, unsplash_id, field_url, read_media_metadata
from .media_metadata import metadata_hints
from .photo_license import CONFIRMED_MATCHES, merge_material, merge_web_evidence
from .public_web import FetchError, fetch, public_url
from .reverse_search import source_key, source_url
from .stock_sources import PROVIDER_NAMES, STOCK_SOURCES, card_from_clue, card_identity, filename_hint, media_identity
from .visual_match import Geometry, normalized, same_crop

LINK_WORKERS = 6
BACKIEE_TERMS = 'https://backiee.com/terms-and-conditions'
BACKIEE_HOSTS = {'backiee.com', 'www.backiee.com'}
STOCK_TERMS = 'https://www.magnific.com/ai/docs/licenses-attribution'
STOCK_CDNS = {'img.freepik.com', 'img.magnific.com'}
STOCK_PAGES = {'www.freepik.com', 'www.magnific.com'}
IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.avif'}
IMAGE_FORMATS = ('JPEG', 'PNG', 'WEBP', 'GIF', 'AVIF')
READ_ERRORS = (OSError, ValueError, SyntaxError, Image.DecompressionBombError)


def _target(value):
    url = public_url(value)
    if not url:
        return None
    parsed = urlsplit(url)
    if parsed.hostname in {'ya.ru', 'yandex.ru', 'yandex.com'} and parsed.path == '/images/search':
        query = parse_qs(parsed.query)
        return source_url((query.get('img_url') or [''])[0])
    return source_url(url)


class ImagePage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.images = []
        self.photos = []
        self.title = ''
        self.author = ''
        self.publisher = ''
        self.original = ''
        self.canonical = ''
        self.source_links = []
        self.read_title = False
        self.anchor = ''
        self.anchor_text = ''

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        rel = (attrs.get('rel') or '').lower().split()
        if tag == 'meta':
            field = (attrs.get('property') or attrs.get('name') or attrs.get('itemprop') or '').lower()
            value = attrs.get('content') or ''
            if value and field in {'og:image', 'og:image:url', 'og:image:secure_url', 'twitter:image', 'image'}:
                self.images.append(value)
            if not self.title and field in {'og:title', 'twitter:title'}:
                self.title = _plain(value, 150)
            if not self.author and field in {'author', 'article:author'} and not value.startswith(('https:', 'http:')):
                self.author = _plain(value, 150)
            if field == 'og:site_name':
                self.publisher = _plain(value, 150)
        if tag == 'link' and 'canonical' in rel:
            self.canonical = attrs.get('href') or ''
        if tag in {'a', 'link'} and {'original', 'via', 'source'}.intersection(rel):
            self.original = self.original or (attrs.get('href') or '')
        if tag == 'title':
            self.read_title = True
        if tag == 'a':
            self.anchor = attrs.get('href') or ''
            self.anchor_text = ''
        if tag == 'img' and len(self.photos) < 96:
            values = [attrs.get(field) for field in ('data-src', 'data-original', 'data-lazy-src', 'src')]
            srcset = attrs.get('srcset') or attrs.get('data-srcset') or ''
            if srcset and not srcset.lstrip().startswith('data:'):
                variants = [item.split() for item in srcset.split(',')[:8] if item.strip()]
                values.extend(item[0] for item in reversed(variants[-3:]))
            for value in values:
                if value and not value.lower().startswith('data:') and value not in self.photos:
                    self.photos.append(value)
                if len(self.photos) == 96:
                    break


    def handle_data(self, data):
        if self.read_title and not self.title:
            self.title = _plain(data, 150)
        if self.anchor and len(self.anchor_text) < 90:
            self.anchor_text += data[:90]

    def handle_endtag(self, tag):
        if tag == 'title':
            self.read_title = False
        if tag == 'a':
            if self.anchor and len(self.source_links) < 8 and re.fullmatch(
                r'(?:source|original (?:image|photo|source)|image credit|фотоисточник|первоисточник|источник фото)',
                ' '.join(self.anchor_text.split()).casefold().strip(':»« '),
            ):
                self.source_links.append(self.anchor)
            self.anchor = ''
            self.anchor_text = ''


def _sample(image):
    return image.convert('RGB').resize((96, 96), Image.Resampling.LANCZOS)


def source_visual(asset, report_previews):
    if '_source_visual' not in asset:
        asset['_source_visual'] = (None, None)
        image_reader = asset.get('_read_original')
        original = image_reader() if image_reader else asset.get('_comparison_bytes')
        for data, geometry in ((original, True), (report_previews.get(asset['sha256']), False)):
            if not data:
                continue
            try:
                with Image.open(BytesIO(data), formats=SAFE_IMAGE_DECODERS) as image:
                    if image.width * image.height > MAX_LOCAL_PIXELS:
                        continue
                    view = normalized(image)
                    asset['_source_visual'] = (_sample(view), Geometry(view) if geometry else None)
                    break
            except READ_ERRORS:
                continue
    return asset['_source_visual']


def _image(data):
    with Image.open(BytesIO(data), formats=IMAGE_FORMATS) as image:
        if image.width * image.height > settings.web_image_max_pixels:
            raise FetchError('картинка превышает допустимый размер')
        if getattr(image, 'is_animated', False):
            image.verify()
            return {'sha256': sha256(data).hexdigest(), 'hash_only': True}
        view = normalized(image)
        return {'sha256': sha256(data).hexdigest(), 'size': view.size,
                'pixels': pixel_hash(view) if view.width * view.height <= 2_000_000 else None,
                'phash': int(image_phash(view), 16), 'sample': _sample(view), 'visual': Geometry(view)}


def _web_image(response):
    if response.content_type == 'image/svg+xml':
        try:
            if _xml(response.data).tag in {'svg', '{http://www.w3.org/2000/svg}svg'}:
                return {'sha256': sha256(response.data).hexdigest(), 'hash_only': True}
        except (SyntaxError, ValueError):
            pass
        raise FetchError('сайт вернул неподдерживаемую SVG-разметку')
    return _image(response.data)


def _difference(left, right):
    channels = ImageStat.Stat(ImageChops.difference(left, right)).mean
    return sum(channels) / len(channels)


def _crop_distance(full, smaller, ratio):
    width, height = (96, round(96 / ratio)) if ratio >= 1 else (round(96 * ratio), 96)
    if min(width, height) < 34:
        return 255
    for fraction in (1, 0.82):
        w, h = round(width * fraction), round(height * fraction)
        for x, y in ((0.5, 0.5), (0, 0.5), (1, 0.5), (0.5, 0), (0.5, 1)):
            dx, dy = round((96 - w) * x), round((96 - h) * y)
            if _difference(full.crop((dx, dy, dx + w, dy + h)).resize((96, 96), Image.Resampling.BILINEAR), smaller) <= 12:
                return 12
    return 255


def _match(asset, candidate, sample, visual=None):
    if candidate.get('api_sha1'):
        if asset.get('sha1') == candidate['api_sha1']:
            return 0, 'bytes', 'Совпадение SHA-1 исходного файла Wikimedia Commons'
        return None
    if asset['sha256'] == candidate['sha256']:
        return 0, 'bytes', 'Файл совпал с загруженным изображением'
    if candidate.get('hash_only') or asset.get('frames', 1) > 1:
        return None
    if candidate['pixels'] and asset.get('pixel_sha256') == candidate['pixels']:
        return 0, 'pixels', 'Декодированные пиксели совпали'
    if not sample or not asset.get('phash') or min(asset['width'], asset['height'], *candidate['size']) < 96:
        return None
    width, height = candidate['size']
    ratio = (width / height) / (asset.get('visual_width', asset['width']) / asset.get('visual_height', asset['height']))
    other = candidate['sample']
    distance = (int(asset['phash'], 16) ^ candidate['phash']).bit_count()
    color = _difference(sample, other)
    textured = max(ImageStat.Stat(sample.convert('L')).stddev) > 12
    if 0.96 <= ratio <= 1.04 and distance <= 5 and color <= 17 and textured:
        return 1, 'transformed', 'Совпадение после изменения размера или сжатия'
    if textured and visual and candidate.get('visual') and same_crop(visual, candidate['visual']):
        return 1, 'transformed', 'Совпадение после геометрической сверки изображения'
    if 0.92 <= ratio <= 1.08 and distance <= 8 and color <= 30 and textured:
        return 2, 'similar', 'Возможное совпадение с другой обрезкой или обработкой'
    if textured and (0.45 <= ratio <= 0.96 or 1.04 <= ratio <= 2.2) and (
        _crop_distance(other, sample, 1 / ratio) <= 12 or _crop_distance(sample, other, ratio) <= 12
    ):
        return 2, 'similar', 'Возможная обрезанная копия'
    return None


def _stock_card(url):
    parsed = urlsplit(url)
    identity = media_identity(url)
    if identity and (card := card_from_clue(*identity)):
        return card
    if parsed.hostname not in STOCK_CDNS:
        return None
    name = re.fullmatch(r'/(premium|free)-(photo|vector)/([a-z0-9-]+)_\d+-(\d+)\.[a-z]+',
                        unquote(parsed.path), re.IGNORECASE)
    if name:
        return f'https://www.magnific.com/{name[1]}-{name[2]}/{name[3]}_{name[4]}.htm'
    return None


def _ria_gallery(response):
    if urlsplit(response.url).hostname not in {'ria.ru', 'www.ria.ru'}:
        return {}
    try:
        document = html.fromstring(response.data.decode('utf-8', errors='replace'))
    except (ValueError, etree.Error):
        return {}
    result = {}
    for item in document.xpath('//*[contains(concat(" ", normalize-space(@class), " "), " photoview__open ")]')[:64]:
        ids = set()
        for url in item.xpath('.//a[@href]/@href'):
            address = urlsplit(urljoin(response.url, url))
            if address.hostname in {'riamediabank.ru', 'www.riamediabank.ru'} and address.scheme == 'https':
                if match := re.fullmatch(r'/images/item/([1-9]\d{3,15})/?', address.path):
                    ids.add(match[1])
        if len(ids) != 1:
            continue
        credit = _plain(' '.join(item.xpath('.//*[contains(@class,"photoview__copyright")]//text()')), 200)
        if not credit:
            credit = next((_plain(value, 200) for value in item.xpath('.//a/text()') if '© РИА Новости' in value), '')
        author = credit.partition('/')[2].strip()
        for value in item.xpath('.//img/@src | .//img/@data-src'):
            if media := public_url(urljoin(response.url, value)):
                result[media] = {'source_leads': [card_from_clue('ria', next(iter(ids)))], 'author_hint': author,
                                 'provider_hint': PROVIDER_NAMES['ria']}
    return result


def _page_images(response, gallery):
    page = ImagePage()
    page.feed(response.data.decode('utf-8', errors='replace'))
    by_url, original = page_declarations(response.data, response.url, source_links=page.source_links)
    page.original = page.original or original
    urls = []
    if urlsplit(response.url).hostname in BACKIEE_HOSTS:
        primary = next((match[1] for value in page.images if (match := re.search(
            r'/static/wallpapers/(?:[0-9]+x[0-9]+/)?([0-9]+)\.(?:jpe?g|webp|png)', value, re.I
        ))), None)
        if primary:
            # Use only actual media URLs published on the card for its primary photo.
            paths = re.findall(rf'/static/wallpapers/(?:[0-9]+x[0-9]+/)?{primary}\.(?:jpe?g|webp|png)',
                               unescape(response.data.decode('utf-8', errors='replace')), re.I)
            variants = [urljoin(response.url, path) for path in dict.fromkeys(paths)
                        if re.search(r'/(?:1000x[0-9]+|1920x[0-9]+|3840x[0-9]+|5120x[0-9]+)/', path)]
            page.images.extend(value for value in variants if value not in page.images)
    for value in [*page.images, *by_url, *gallery, *page.photos]:
        if url := public_url(urljoin(response.url, value)):
            host, path = urlsplit(url).hostname, urlsplit(url).path
            if (url != response.url and url not in urls and host not in {'mc.yandex.ru', 'www.google-analytics.com'}
                    and not re.search(r'/(?:tracking-pixel|beacon)(?:[./_-]|$)', path, re.I)):
                urls.append(url)
    if identity := card_identity(response.url):
        if identity[0] == 'adobe':
            for url in tuple(urls):
                if media_identity(url) != identity or not urlsplit(url).path.lower().endswith('.jpg'):
                    continue
                # Adobe publishes watermarked previews at several sizes using the same asset token.
                address = urlsplit(url)
                path = re.sub(r'/\d{3,4}_F_(?=[1-9]\d{4,15}_)', '/240_F_', address.path, count=1)
                variant = address._replace(path=path).geturl()
                if variant not in urls:
                    urls.append(variant)
        urls.sort(key=lambda url: identity != media_identity(url))
    return page, [(url, by_url.get(url, [])) for url in urls]


def _describe(response, deadline, read, *, page_hint=None, stats=None):
    if not source_url(response.url):
        raise FetchError('переход на служебную страницу')
    is_image = response.content_type.startswith('image/') or (
        response.content_type in {'', 'application/octet-stream'}
        and PurePosixPath(urlsplit(response.url).path).suffix.lower() in IMAGE_SUFFIXES
    )
    if is_image:
        return [{**_web_image(response), 'url': response.url, 'media': response.url, 'primary_media': True,
                 'source_type': 'direct_media', 'image_data': response.data, 'image_on_page': False}], [], []
    if response.content_type and response.content_type not in {'text/html', 'application/xhtml+xml'}:
        raise FetchError('сайт вернул неподдерживаемый тип содержимого')
    if len(response.data) > 1_500_000:
        raise FetchError('размер HTML превышает допустимый предел')
    gallery = _ria_gallery(response)
    page, entries = _page_images(response, gallery)
    primary_media = {public_url(urljoin(response.url, value)) for value in page.images}
    if identity := card_identity(response.url):
        primary_media.update(url for url, _ in entries if media_identity(url) == identity)
    if photo_id := unsplash_id(response.url):
        if page.canonical and unsplash_id(urljoin(response.url, page.canonical)) != photo_id:
            raise FetchError('каноническая карточка Unsplash относится к другому материалу')
        primary_paths = {urlsplit(value).path for value in primary_media if value
                         and urlsplit(value).hostname in {'images.unsplash.com', 'plus.unsplash.com'}}
        entries = [(url, declarations) for url, declarations in entries
                   if urlsplit(url).path in primary_paths or any(
                       unsplash_id(urljoin(response.url, field_url(row.get('mainEntityOfPage') or row.get('@id')))) == photo_id
                       for _, row in declarations
                   )]
        primary_media = {url for url, _ in entries}
    candidates, errors = [], []
    hints = set(page_hint or ())
    identity = card_identity(response.url)
    entries.sort(key=lambda entry: (not (identity and media_identity(entry[0]) == identity),
                                     entry[0] not in hints, entry[0] not in gallery,
                                     not entry[1], entry[0] not in primary_media))
    processed = 0
    for url, declarations in entries[:32]:
        if monotonic() >= deadline:
            break
        processed += 1
        try:
            media = read(url, deadline, settings.web_image_max_bytes)
            record = _web_image(media)
        except READ_ERRORS as exc:
            prefix = 'Основное изображение: ' if url in primary_media or declarations else ''
            errors.append(prefix + (str(exc) if isinstance(exc, FetchError) else 'не удалось прочитать картинку'))
            continue
        retained = stats is None or stats['retained_bytes'] + len(media.data) <= 24 * 1024 * 1024
        if retained and stats is not None:
            stats['retained_bytes'] += len(media.data)
        candidates.append({**record, 'url': response.url, 'media': media.url, 'title': page.title,
                           'page_author': page.author, 'publisher': page.publisher, 'declarations': declarations,
                           'page_data': response.data, 'image_on_page': True, 'image_data': media.data if retained else None,
                           'primary_media': url in primary_media or bool(declarations),
                           'gallery_clues': gallery.get(url),
                           'source_type': 'stock_card' if card_identity(response.url) else 'published_page'})
    if stats is not None:
        stats['pending_media'] += len(entries) - processed
        stats['media_failed'] += len(errors)
    addresses = dict.fromkeys(
        url for value in (page.original, page.canonical, *page.source_links)
        if value and (url := source_url(urljoin(response.url, value))) and source_key(url) != source_key(response.url)
    )
    return candidates, list(addresses)[:5], errors


def _material(candidate, match, deadline, read):
    rank, kind, message = match
    parsed = urlsplit(candidate['url'])
    title = candidate.get('title') or parsed.hostname
    result = {'title': title, 'url': candidate['url'], 'match': message, 'match_kind': kind,
              'media_url': candidate['media'], 'matched_media': [candidate['media']],
              'verification': 'possible' if rank == 2 else 'verified',
              'source_type': candidate.get('source_type', 'published_page')}
    if candidate.get('publisher'):
        result['publisher'] = candidate['publisher']
    if candidate.get('page_author'):
        result['page_author'] = candidate['page_author']
    if rank == 2:
        return result, None
    if record := candidate.get('commons_material'):
        licence = record['license']
        result.update(license_source=record['license_source'], author=record['author'])
        if licence.get('kind'):
            result.update(terms_url=licence['url'], terms=f'Для этого изображения указана {licence["name"]}.')
        return result, record | {'match': message, 'match_kind': kind}

    metadata = read_media_metadata(candidate.get('image_data'), candidate['media'], deadline, read)
    gallery = candidate.get('gallery_clues') or {}
    clues = gallery | {key: value for key, value in metadata_hints(metadata).items() if value}
    if clues:
        result['metadata_hints'] = clues
    leads = [*gallery.get('source_leads', []), *clues.get('source_leads', [])]
    if identity := media_identity(candidate['media']):
        provider, asset_id = identity
        result.update(asset_id=asset_id, provider_hint=PROVIDER_NAMES[provider], official_media=True)
        if terms := STOCK_SOURCES[provider].terms:
            result['agreement_url'] = terms
        if card := card_from_clue(provider, asset_id):
            leads.append(card)
    if hint := filename_hint(candidate['media']):
        leads.append(hint['url'])
        result.setdefault('provider_hint', PROVIDER_NAMES['lori'])
        result.setdefault('asset_id', hint['id'])
    result['source_leads'] = list(dict.fromkeys(leads))
    for key in ('author_hint', 'provider_hint'):
        if clues.get(key):
            result.setdefault(key, clues[key])
    record = {'title': title, 'url': candidate['url'], 'media_url': candidate['media'],
              'author': '', 'match': message, 'match_kind': kind}
    if not candidate.get('image_on_page') or not source_url(candidate['url'], reverse=True):
        result['license_rejection'] = 'metadata_unbound' if clues else 'card_identity_missing'
        return result, None
    evidence = extract_license(
        candidate['url'], candidate['media'], page_data=candidate.get('page_data', b''),
        declarations=candidate.get('declarations', []), image_on_page=candidate.get('image_on_page', False),
        deadline=deadline, read=read, image_data=candidate.get('image_data'),
        image_primary=candidate.get('primary_media', False), metadata=metadata,
    )
    if evidence.get('source'):
        result['license_source'] = evidence['source']
    if evidence.get('url'):
        result['terms_url'] = evidence['url']
    if evidence.get('notice'):
        result['terms'] = evidence['notice']
    for key in ('asset_id', 'provenance', 'evidence_scope', 'rights_holder'):
        if key in evidence:
            result[key] = record[key] = evidence[key]
    if evidence.get('evidence_scope'):
        record['checked_at'] = datetime.now(UTC).isoformat(timespec='seconds')
    if licence := evidence.get('license'):
        card_author = candidate.get('page_author') if evidence.get('provenance') == 'official_catalog' else ''
        if author := evidence.get('author') or card_author:
            result['author'] = record['author'] = author
        if parsed.hostname in {'www.flickr.com', 'flickr.com'} and candidate.get('primary_media'):
            evidence['source'] = result['license_source'] = 'Flickr'
        result.setdefault('terms', f'Для этого изображения указана {licence["name"]}.')
        return result, record | {'license': licence, 'license_source': evidence['source'],
                                 'source_type': result['source_type']}
    if evidence.get('conflict'):
        result['license_conflict'] = True
        result['license_rejection'] = 'license_conflict'
        return result, record | {'license': {}, 'license_conflict': True, 'license_source': evidence['source']}
    if parsed.hostname in BACKIEE_HOSTS and re.fullmatch(r'/wallpaper/[^/]+/\d+/?', parsed.path):
        media = urlsplit(candidate['media'])
        if media.hostname not in BACKIEE_HOSTS or not media.path.startswith('/static/wallpapers/'):
            return result, None
        if rank != 0 and not candidate.get('primary_media'):
            return result, None
        try:
            terms = read(BACKIEE_TERMS, deadline, 400_000)
            if urlsplit(terms.url).hostname not in BACKIEE_HOSTS or 'terms' not in urlsplit(terms.url).path:
                raise FetchError('условия перенаправлены на другую страницу')
            text = PlainText()
            text.feed(terms.data.decode('utf-8', errors='replace'))
            text.close()
            policy = ' '.join(' '.join(text.parts).split()).casefold()
        except READ_ERRORS as exc:
            result.update(terms=f'Условия площадки недоступны: {_check_error(exc)}.', terms_failed=True)
            return result, None
        personal = re.search(r'personal.{0,48}non[\s‑–-]?commercial|non[\s‑–-]?commercial.{0,48}personal', policy)
        permission = re.search(r'commercial (?:use|usage).{0,90}(?:requires?|must.{0,12}obtain|only with).{0,55}'
                               r'(?:permission|consent|authori[sz]ation)', policy)
        if personal and permission:
            result.update(terms_url=terms.url, terms='Для коммерческого использования нужно разрешение правообладателя.')
            record['license_source'] = 'Backiee'
            record['license'] = {'kind': 'backiee_personal', 'name': 'Backiee · личное использование',
                                 'url': terms.url, 'commercial_allowed': False, 'restrictions': []}
            return result, record
        result.update(terms='Условия личного и коммерческого использования не удалось подтвердить.', terms_failed=True)
    if parsed.hostname in STOCK_PAGES and parsed.path.startswith(('/premium-photo/', '/premium-vector/')):
        asset_id = re.search(r'_(\d+)\.htm$', parsed.path)
        media = urlsplit(candidate['media'])
        if (asset_id and media.hostname in STOCK_CDNS
                and media.path.split('/')[1:2] == parsed.path.split('/')[1:2]
                and re.search(rf'-{asset_id[1]}\.[a-z]+$', media.path, re.I)):
            try:
                terms = read(STOCK_TERMS, deadline, 400_000)
                if urlsplit(terms.url).hostname not in STOCK_PAGES or 'license' not in urlsplit(terms.url).path:
                    raise FetchError('страница условий не совпала')
            except READ_ERRORS as exc:
                result.update(terms=_check_error(exc), terms_failed=True)
                return result, None
            result.update(terms_url=STOCK_TERMS,
                          terms='Скачайте этот материал с подходящей лицензией и сохраните её.')
            record['license_source'] = 'Правило Magnific / Freepik'
            record['license'] = {'kind': 'stock_download', 'name': 'Magnific / Freepik · премиум-материал',
                                 'url': STOCK_TERMS, 'restrictions': ['Требуется лицензия на скачанный материал.']}
            return result, record
    if parsed.hostname in STOCK_CDNS and parsed.path.startswith('/premium-'):
        result.update(terms_url=STOCK_TERMS, terms='Найдена премиум-копия. Условия проверьте в карточке материала.')

    identity = card_identity(candidate['url'])
    media = media_identity(candidate['media'])
    result['license_rejection'] = ('media_identity_missing' if identity and not media else
                                  'identity_mismatch' if identity and identity != media else
                                  'source_unavailable' if result.get('terms_failed') else
                                  evidence.get('rejection') or 'no_material_license')
    return result, None


def _check_error(error):
    if isinstance(error, FetchError):
        if 'HTTP 403' in str(error):
            return 'Требуется ручная проверка: доступ к странице ограничен (HTTP 403).'
        return str(error)
    return 'Не удалось прочитать ответ сайта.'


def _commons_candidates(target, deadline, read):
    response = commons.card(target, min(deadline, monotonic() + 8), read)
    if not response:
        return None
    info, material = response
    urls = commons.media_urls(info)
    if not urls or not re.fullmatch(r'[0-9a-f]{40}', info.get('sha1') or ''):
        raise FetchError('Commons API не вернул адрес или SHA-1 исходного файла')
    base = {'url': material['url'], 'media': material.get('media_url') or urls[0],
            'commons_material': material, 'primary_media': True, 'title': material['title'], 'page_author': material['author'],
            'source_type': 'commons_file'}
    candidates = [base | {'api_sha1': info['sha1'], 'sha256': 'commons:' + info['sha1']}]
    errors = []
    for url in urls:
        try:
            reply = read(url, deadline, settings.web_image_max_bytes)
            if urlsplit(reply.url).hostname not in {'thumb.wikimedia.org', 'upload.wikimedia.org'} or (
                unquote(urlsplit(reply.url).path) != unquote(urlsplit(url).path)
            ):
                raise FetchError('адрес файла Commons изменился при переадресации')
            candidates.append(base | _image(reply.data))
        except READ_ERRORS as exc:
            errors.append(_check_error(exc))
    check = {'url': target, 'status': 'checked' if len(candidates) > 1 else 'incomplete',
             'reason': '; '.join(dict.fromkeys(errors))[:320], 'via': 'commons_api', 'media_checked': len(candidates) - 1}
    return candidates, check


def _inspect(target, deadline, read, hints, target_only=False):
    try:
        if checked := _commons_candidates(target, deadline, read):
            return checked
    except READ_ERRORS:
        # Public HTML is still an independent way to verify a known card.
        pass
    reasons = []
    candidates = []
    pending = [(target, 0, False)]
    visited = set()
    source_failures = []
    root_transport = {}
    media_stats = {'pending_media': 0, 'media_failed': 0, 'retained_bytes': 0}
    while pending and len(visited) < 5 and monotonic() < deadline:
        url, depth, stock = pending.pop(0)
        identity = source_key(url)
        if identity in visited:
            continue
        visited.add(identity)
        try:
            response = read(url, deadline, settings.web_image_max_bytes)
            if not depth:
                root_transport = response.transport
            if stock and identity != source_key(response.url):
                raise FetchError('каталог перенаправил на материал другого типа или с другим идентификатором')
            if identity[0] == 'stock_card' and source_key(response.url) != identity:
                raise FetchError('фотобанк перенаправил на другую карточку материала')
            if identity[:2] == ('flickr.com', 'photo') and source_key(response.url) != identity:
                raise FetchError('Flickr перенаправил на страницу другого материала')
            if (requested_photo := unsplash_id(url)) and unsplash_id(response.url) != requested_photo:
                raise FetchError('Unsplash перенаправил на страницу другого материала')
            visited.add(source_key(response.url))
            found, originals, issues = _describe(response, min(deadline, monotonic() + settings.page_media_seconds), read,
                                                  page_hint=hints if depth == 0 else None, stats=media_stats)
            candidates.extend(found)
            reasons.extend(issues)
        except READ_ERRORS as exc:
            if not depth:
                check = {'url': target, 'status': 'unavailable', 'reason': _check_error(exc)}
                if isinstance(exc, FetchError) and exc.transport:
                    check['transport'] = exc.transport
                return [], check
            source_failures.append(url)
            reasons.append(f'исходная страница {urlsplit(url).hostname}: ' + _check_error(exc))
            continue
        if depth >= 3:
            continue
        stock_card = _stock_card(response.url)
        if stock_card:
            pending.append((stock_card, depth + 1, True))
        pending.extend((original, depth + 1, False) for original in originals
                       if not target_only or urlsplit(original).hostname == urlsplit(response.url).hostname)
        if response.link:
            linked = re.search(r'<([^>]+)>\s*;\s*rel\s*=\s*"?canonical', response.link, re.IGNORECASE)
            if linked and (canonical := source_url(urljoin(response.url, linked[1]))) and (
                not target_only or urlsplit(canonical).hostname == urlsplit(response.url).hostname
            ):
                pending.append((canonical, depth + 1, False))
    if not candidates and not reasons:
        reasons.append('на странице не найдено доступное изображение для сверки')
    incomplete = (bool(media_stats['pending_media']) or any(reason.startswith('Основное изображение:') for reason in reasons)
                  or not any(candidate.get('primary_media') for candidate in candidates))
    check = {'url': target, 'status': ('incomplete' if incomplete else 'checked') if candidates else 'unavailable',
             'reason': '; '.join(dict.fromkeys(reasons))[:320],
             'media_checked': len(candidates)}
    check.update({key: media_stats[key] for key in ('pending_media', 'media_failed') if media_stats[key]})
    if source_failures:
        check['source_failures'] = source_failures
    if root_transport:
        check['transport'] = root_transport
    return candidates, check


def _link_targets(urls, assets):
    targets = {}
    skipped = defaultdict(int)
    received = 0
    for row in urls:
        received += 1
        value = row.get('url') if isinstance(row, dict) else row
        target = _target(value)
        if not target:
            skipped['unsupported_url'] += 1
            continue
        key = source_key(target)
        if key in targets:
            skipped['duplicate'] += 1
            entry = targets[key]
            if target.startswith('https://') and entry['url'].startswith('http://'):
                entry['url'] = target
        else:
            entry = targets[key] = {'url': target, 'slides': set()}
        if isinstance(row, dict):
            entry['slides'].update(row.get('slides', ()))
    scoped = any(asset.get('slides') for asset in assets)
    targets = sorted(targets.values(), key=lambda entry: (
        not (card_identity(entry['url']) or urlsplit(entry['url']).path.startswith('/wiki/File:')),
        not entry['slides'],
    ))
    if not scoped:
        for entry in targets:
            entry['slides'].clear()
    return targets, received, dict(skipped)


def _comparison_index(assets):
    indexes = {field: defaultdict(set) for field in ('sha1', 'pixel_sha256', 'phash', 'slide')}
    for asset in assets.values():
        sha = asset['sha256']
        for field in ('sha1', 'pixel_sha256'):
            if value := asset.get(field):
                indexes[field][value].add(sha)
        if value := asset.get('phash'):
            phash = int(value, 16)
            # Up to eight changed bits leave at least one of these bands unchanged.
            for shift in range(0, 64, 7):
                indexes['phash'][shift, (phash >> shift) & 127].add(sha)
        for slide in asset.get('slides', ()):
            indexes['slide'][slide].add(sha)
    return indexes


def _comparison_targets(candidate, entry, assets, indexes):
    if len(assets) <= 1:
        return set(assets)
    keys = {candidate['sha256']} & assets.keys()
    if api_sha1 := candidate.get('api_sha1'):
        return keys | indexes['sha1'][api_sha1]
    if candidate.get('hash_only'):
        return keys
    if pixel_hash := candidate.get('pixels'):
        keys.update(indexes['pixel_sha256'][pixel_hash])
    if entry['slides']:
        for slide in entry['slides']:
            keys.update(indexes['slide'][slide])
    if not entry['slides'] and len(assets) <= LINK_WORKERS:
        keys.update(assets)
    else:
        for shift in range(0, 64, 7):
            keys.update(indexes['phash'][shift, (candidate['phash'] >> shift) & 127])
    return keys


def compare_links(assets, urls, previews, *, image_hints=None, read=None, deadline=None, target_only=False,
                  on_progress=None):
    """Check bounded batches, with exact lookups across the audit and visual checks by slide."""
    read = read or fetch
    targets, received, skipped = _link_targets(urls, assets)
    eligible = len(targets)
    assets = {asset['sha256']: asset for asset in assets}
    indexes = _comparison_index(assets)
    image_hints = image_hints or {}
    if deadline is None:
        batches = (eligible + LINK_WORKERS - 1) // LINK_WORKERS
        deadline = monotonic() + min(settings.linked_search_max_seconds, max(
            settings.source_check_seconds, batches * settings.source_check_seconds + 10))
    findings, checks = {}, []
    policies, samples = {}, {}
    totals = {'received': received, 'eligible': eligible, 'processed': 0, 'checked': 0,
              'skipped': sum(skipped.values()), 'skip_reasons': skipped, 'pending': eligible}
    if on_progress:
        on_progress(dict(totals))
    for start in range(0, eligible, LINK_WORKERS):
        if monotonic() >= deadline:
            break
        batch = targets[start:start + LINK_WORKERS]
        fetch_deadline = min(deadline, monotonic() + settings.source_check_seconds)
        with ThreadPoolExecutor(max_workers=LINK_WORKERS) as pool:
            futures = [pool.submit(_inspect, entry['url'], fetch_deadline, read,
                                   image_hints.get(entry['url']), target_only) for entry in batch]
            for entry, future in zip(batch, futures):
                candidates, check = future.result()
                checks.append(check)
                if entry['slides']:
                    check['slides'] = sorted(entry['slides'])
                matched, possible = set(), set()
                for candidate in candidates:
                    for sha in sorted(_comparison_targets(candidate, entry, assets, indexes)):
                        asset = assets[sha]
                        match = _match(asset, candidate, None)
                        if not match and not candidate.get('api_sha1') and not candidate.get('hash_only'):
                            if sha not in samples:
                                samples[sha] = source_visual(asset, previews)
                            match = _match(asset, candidate, *samples[sha])
                        if not match:
                            continue
                        if match[1] in CONFIRMED_MATCHES:
                            matched.add(asset.get('id') or sha)
                        else:
                            possible.add(asset.get('id') or sha)
                        key = (source_key(candidate['url']), candidate['sha256'], match)
                        if key not in policies:
                            policies[key] = _material(candidate, match, deadline, read)
                        evidence, material = policies[key]
                        result = findings.setdefault(sha, {'links': {}, 'labels': [], 'materials': {}})
                        evidence = evidence | {'checked_url': entry['url']}
                        current = result['links'].get(candidate['url'])
                        result['links'][candidate['url']] = merge_web_evidence(current, evidence)
                        if material:
                            material_key = source_key(material['url'])
                            result['materials'][material_key] = merge_material(result['materials'].get(material_key), material)
                        if len(result['labels']) < 6:
                            labels = [candidate.get('title'), candidate.get('page_author')]
                            for _, declaration in candidate.get('declarations', []):
                                labels.extend(_name(declaration.get(key)) for key in (
                                    'name', 'creator', 'copyrightHolder', 'creditText', 'identifier'))
                            if not candidate.get('title') and urlsplit(candidate['url']).hostname in STOCK_CDNS:
                                labels.append(PurePosixPath(unquote(urlsplit(candidate['url']).path)).stem
                                              .split('_', 1)[0].replace('-', ' '))
                            result['labels'] = list(dict.fromkeys(result['labels'] + list(filter(None, labels))))[:6]
                if matched:
                    check['matched_images'] = sorted(matched)
                    if check['status'] != 'incomplete':
                        check['status'] = 'matched'
                if possible - matched:
                    check['possible_images'] = sorted(possible - matched)
                totals['checked'] += check['status'] in {'checked', 'matched'}
                totals['processed'] += 1
                totals['pending'] -= 1
        if on_progress:
            on_progress(dict(totals))
    for entry in targets[totals['processed']:]:
        check = {'url': entry['url'], 'status': 'pending', 'reason': 'Истёк бюджет проверки предоставленных ссылок.'}
        if entry['slides']:
            check['slides'] = sorted(entry['slides'])
        checks.append(check)
    for item in findings.values():
        item['links'] = list(item['links'].values())
        item['materials'] = list(item['materials'].values())
    return totals | {'matched': len({identifier for check in checks for identifier in check.get('matched_images', ())}),
                     'pages': checks}, findings
