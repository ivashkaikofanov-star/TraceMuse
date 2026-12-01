"""Official catalog policies and rules for binding a card to its own preview."""

import base64
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

from lxml import etree, html


@dataclass(frozen=True)
class StockSource:
    name: str
    hosts: frozenset[str]
    card_path: re.Pattern
    media_hosts: frozenset[str]
    media_path: re.Pattern
    terms: str


STOCK_SOURCES = {
    'istock': StockSource(
        'iStock', frozenset({'istockphoto.com', 'www.istockphoto.com'}),
        re.compile(r'/(?:[^/]+/)*[^/]+-gm([1-9]\d{4,15})-\d+/?'), frozenset({'media.istockphoto.com'}),
        re.compile(r'/(?:id/([1-9]\d{4,15})/[^?#]+|(?:[^/]+/)*[^/]+-gm([1-9]\d{4,15})-\d+\.[a-z]+)', re.I),
        'https://www.istockphoto.com/legal/license-agreement',
    ),
    'ria': StockSource(
        'РИА Новости Медиабанк', frozenset({'riamediabank.ru', 'www.riamediabank.ru'}),
        re.compile(r'/media/([1-9]\d{3,15})\.html'), frozenset({'img.riamediabank.ru', 'riamediabank.ru'}),
        re.compile(r'/images/vol\d+/media/original/(?:\d+/)+0*([1-9]\d{3,15})_[^/]+\.[a-z]+', re.I),
        'https://riamediabank.ru/docs/about/license.html',
    ),
    'getty': StockSource(
        'Getty Images', frozenset({'gettyimages.com', 'www.gettyimages.com'}),
        re.compile(r'/detail/(?:[^/]+/)+([1-9]\d{4,15})/?'), frozenset({'media.gettyimages.com'}),
        re.compile(r'/id/([1-9]\d{4,15})/[^?#]+'), 'https://www.gettyimages.com/eula',
    ),
    'adobe': StockSource(
        'Adobe Stock', frozenset({'stock.adobe.com'}),
        re.compile(r'/(?:[a-z]{2}/)?(?:images/(?:[^/]+/)?|stock-photo/id/)?([1-9]\d{4,15})/?'),
        frozenset({'as1.ftcdn.net', 'as2.ftcdn.net', 't3.ftcdn.net'}),
        re.compile(r'/(?:[^/]+/)*(?:\d+_F_|AdobeStock_)([1-9]\d{4,15})(?:_[^/]+)?\.[a-z]+', re.I),
        'https://stock.adobe.com/license-terms',
    ),
    'lori': StockSource(
        'Фотобанк Лори', frozenset({'lori.ru', 'www.lori.ru'}), re.compile(r'/([1-9]\d{3,15})/?'),
        frozenset({'prv1.lori-images.net', 'prv2.lori-images.net'}),
        re.compile(r'/[^/]+-0*([1-9]\d{3,15})-preview\.jpe?g', re.I), 'https://lori.ru/show/licenses',
    ),
    'shutterstock': StockSource(
        'Shutterstock', frozenset({'shutterstock.com', 'www.shutterstock.com'}),
        re.compile(r'/image-photo/(?:[^/]+-)?([1-9]\d{3,15})/?'), frozenset(),
        re.compile(r'(?!)'), '',
    ),
}

RIA_ENCODED_MEDIA = re.compile(
    r'/images/vol\d+/media/original/(?:\d+/)+0*([1-9]\d{3,15})_'
    r'\d+:\d+:\d+:\d+_\d+x\d+_\d+_\d+_\d+_([A-Za-z0-9+/]+={0,2})_'
    r'\d+:\d+_(?:(\d+)-rus_ria-(\d+)-preview_|_)tp[a-z0-9]+_[a-f0-9]{32}\.jpg', re.I)
LORI_FILENAME_ID = re.compile(r'(?:^|[_-])lori[_-]0*([1-9]\d{3,15})(?=[_-]|\.)', re.I)
PROVIDER_ALIASES = {
    'риа': 'ria', 'риа новости': 'ria', 'риа новости медиабанк': 'ria', 'риа медиабанк': 'ria',
    'ria novosti': 'ria', 'лори': 'lori', 'lori': 'lori', 'фотобанк лори': 'lori',
    'istock': 'istock', 'istockphoto': 'istock', 'getty images': 'getty', 'adobe stock': 'adobe',
    'shutterstock': 'shutterstock',
    'тасс': 'tass', 'tass': 'tass', 'росконгресс': 'roscongress', 'фонд росконгресс': 'roscongress',
}
PROVIDER_NAMES = {key: source.name for key, source in STOCK_SOURCES.items()} | {
    'tass': 'ТАСС', 'roscongress': 'Росконгресс',
}


def _catalog_url(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme == 'https' and parsed.username is None and parsed.password is None
                and parsed.port in (None, 443)):
            return parsed
    except (ValueError, TypeError):
        pass
    return None


def provider_key(name):
    clean = ' '.join(name.casefold().split())
    return clean if clean in PROVIDER_NAMES else PROVIDER_ALIASES.get(clean)


def filename_hint(url):
    if match := LORI_FILENAME_ID.search(PurePosixPath(unquote(urlsplit(url).path)).name):
        return {'provider': 'lori', 'id': match[1], 'url': card_from_clue('lori', match[1]),
                'origin': 'filename_hint'}
    return None


def _ria_encoded_identity(path):
    if not (match := RIA_ENCODED_MEDIA.fullmatch(path)):
        return None
    number, token, first, second = match.groups()
    try:
        text = base64.b64decode(token, validate=True).decode('utf-8')
    except (ValueError, UnicodeError):
        return None
    if text.endswith(' #' + number) and (first is None or first == second == number):
        return 'ria', number
    return None


def card_identity(url):
    if not (parsed := _catalog_url(url)):
        return None
    path = unquote(parsed.path)
    for key, source in STOCK_SOURCES.items():
        if parsed.hostname in source.hosts and (card := source.card_path.fullmatch(path)):
            return key, card[1]
    return None


def media_identity(url):
    if not (parsed := _catalog_url(url)):
        return None
    path = unquote(parsed.path)
    for key, source in STOCK_SOURCES.items():
        if parsed.hostname not in source.media_hosts:
            continue
        if key == 'ria' and RIA_ENCODED_MEDIA.fullmatch(path):
            return _ria_encoded_identity(path)
        if media := source.media_path.fullmatch(path):
            return key, next(group for group in media.groups() if group)
    return None


def card_from_clue(provider, asset_id):
    if not re.fullmatch(r'[1-9]\d{3,15}', asset_id):
        return None
    key = provider_key(provider)
    if key == 'ria':
        return f'https://riamediabank.ru/media/{asset_id}.html'
    if key == 'lori':
        return f'https://lori.ru/{asset_id}'
    if key == 'shutterstock':
        return f'https://www.shutterstock.com/image-photo/{asset_id}'
    if key == 'adobe':
        # Stock redirects the short URL to the canonical title and ID.
        return f'https://stock.adobe.com/{asset_id}'
    return None


def _document(page_data):
    page_data = page_data or b'<html></html>'
    try:
        page_data = page_data.decode('utf-8')
    except UnicodeDecodeError:
        pass  # fall back to the document's own charset declaration
    return html.fromstring(page_data)


def _editorial(page_url, page_data, declarations):
    if re.search(r'/(?:editorial|news-photo)/', urlsplit(page_url).path, re.I):
        return True
    for _, row in declarations:
        if row.get('isEditorial') is True or row.get('editorialUseOnly') is True:
            return True
    try:
        document = _document(page_data)
        labels = document.xpath('//meta[@name="asset:usage"]/@content | '
                                '//*[@data-testid="editorial-label" or @data-testid="editorial-use-only"]/text()')
    except (ValueError, etree.Error):
        return False
    return any(' '.join(label.split()).casefold() in {'editorial use only', 'только редакционное использование'}
               for label in labels)


def _stock_credit(page_url, page_data):
    try:
        document = _document(page_data)
    except (ValueError, etree.Error):
        return ''
    authors = set()
    for anchor in document.xpath('//a[contains(@href,"/portfolio/") or contains(@href,"/photographer/")]'):
        try:
            profile = urlsplit(urljoin(page_url, anchor.get('href')))
        except ValueError:
            continue
        if profile.hostname != urlsplit(page_url).hostname:
            continue
        author = ' '.join(anchor.text_content().split())
        credit = ' '.join(anchor.getparent().text_content().split())
        if author and len(author) <= 150 and re.fullmatch(r'(?:credit|author|автор)\s*:\s*' + re.escape(author), credit, re.I):
            authors.add(author)
    return next(iter(authors)) if len(authors) == 1 else ''


def _lori_card(page_url, media_url, page_data, asset_id):
    try:
        document = _document(page_data)
    except (ValueError, etree.Error):
        return None
    title = ' '.join(document.xpath('string(//title)').split())
    heading = ' '.join(document.xpath('string(//h1)').split())
    text = ' '.join(document.text_content().split())
    if not re.search(r'Лицензии для этого изображения|Использование произведений из фотобанка возможно только после', text, re.I):
        return None
    labels = [title] + [alt for src, alt in ((node.get('src'), node.get('alt', ''))
                                            for node in document.xpath('//img[@src]'))
                        if media_identity(urljoin(page_url, src)) == media_identity(media_url)]
    authors = [author[1].strip() for label in labels
               if (author := re.search(r'фотограф\s+(.{1,100}?)\s*/\s*Фотобанк Лори', label, re.I))]
    editorial_label = document.xpath('//*[normalize-space(text())="Только редакционное использование"]')
    editorial = bool(editorial_label or re.search(rf'Редакционное фото\s+{asset_id}\b', heading + ' ' + title, re.I))
    kinds = [name for name, pattern in (('Стандартная', r'Стандартн(?:ая|ые)'), ('Расширенная', r'Расширенн(?:ая|ые)'))
             if re.search(pattern, text, re.I)]
    return editorial, next(iter(authors), ''), kinds


def catalog_conditions(page_url, image_url, page_data, declarations):
    identity = card_identity(page_url)
    if identity is None or identity != media_identity(image_url):
        return {}
    key, asset_id = identity
    source = STOCK_SOURCES[key]
    editorial = _editorial(page_url, page_data, declarations)
    author = _stock_credit(page_url, page_data) if key in {'istock', 'getty'} else ''
    licence_types = []
    if key == 'lori':
        if not (details := _lori_card(page_url, image_url, page_data, asset_id)):
            return {}
        lori_editorial, author, licence_types = details
        editorial |= lori_editorial
    elif key == 'adobe':
        try:
            document = _document(page_data)
            author = ' '.join(document.xpath('string(//a[@data-t="details-contributor-link"])').split())[:150]
            type_name = ' '.join(document.xpath('string(//*[@data-t="details-panel-license-type-text"])').split())[:80]
            licence_types = [type_name] if type_name else []
        except (ValueError, etree.Error):
            pass
    licence = {
        'kind': 'editorial_only' if editorial else 'paid_license_required',
        'name': f'{source.name} · ' + ('только редакционное использование' if editorial else 'требуется лицензия'),
        'url': source.terms,
        'restrictions': ['Требуется лицензия, охватывающая выбранный способ использования.'],
    }
    if editorial:
        licence['commercial_allowed'] = False
    elif key == 'adobe' and licence_types:
        licence['name'] += f' ({licence_types[0]})'
    return {'source': source.name, 'url': source.terms, 'license': licence, 'asset_id': asset_id,
            'provenance': 'official_catalog', 'evidence_scope': 'Совпадение ID карточки и опубликованного превью',
            'author': author, 'license_types': licence_types,
            'notice': 'Проверьте тип лицензии в карточке и оформите её для нужного использования.'}
