"""Official catalog policies and rules for binding a card to its own preview."""

import re
from dataclasses import dataclass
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
        re.compile(r'/(?:[a-z]{2}/)?images/(?:[^/]+/)?([1-9]\d{4,15})/?'),
        frozenset(f'as{i}.ftcdn.net' for i in range(1, 3)),
        re.compile(r'/(?:[^/]+/)*(?:\d+_F_|AdobeStock_)([1-9]\d{4,15})(?:_[^/]+)?\.[a-z]+', re.I),
        'https://stock.adobe.com/license-terms',
    ),
}


def card_identity(url):
    parsed = urlsplit(url)
    path = unquote(parsed.path)
    for key, source in STOCK_SOURCES.items():
        if parsed.hostname in source.hosts and (card := source.card_path.fullmatch(path)):
            return key, card[1]
    return None


def media_identity(url):
    parsed = urlsplit(url)
    path = unquote(parsed.path)
    for key, source in STOCK_SOURCES.items():
        if parsed.hostname in source.media_hosts and (media := source.media_path.fullmatch(path)):
            return key, next(group for group in media.groups() if group)
    return None


def card_from_clue(provider, asset_id):
    if not re.fullmatch(r'[1-9]\d{3,15}', asset_id):
        return None
    if provider in {'РИА Новости', 'РИА Новости Медиабанк'}:
        return f'https://riamediabank.ru/media/{asset_id}.html'
    return None


def _editorial(page_url, page_data, declarations):
    if re.search(r'/(?:editorial|news-photo)/', urlsplit(page_url).path, re.I):
        return True
    for _, row in declarations:
        if row.get('isEditorial') is True or row.get('editorialUseOnly') is True:
            return True
    try:
        document = html.fromstring(page_data or b'<html></html>')
        labels = document.xpath('//meta[@name="asset:usage"]/@content | '
                                '//*[@data-testid="editorial-label" or @data-testid="editorial-use-only"]/text()')
    except (ValueError, etree.Error):
        return False
    return any(' '.join(label.split()).casefold() in {'editorial use only', 'только редакционное использование'}
               for label in labels)


def _stock_credit(page_url, page_data):
    try:
        document = html.fromstring(page_data or b'<html></html>')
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


def catalog_conditions(page_url, image_url, page_data, declarations):
    identity = card_identity(page_url)
    if identity is None or identity != media_identity(image_url):
        return {}
    key, asset_id = identity
    source = STOCK_SOURCES[key]
    editorial = _editorial(page_url, page_data, declarations)
    licence = {
        'kind': 'editorial_only' if editorial else 'paid_license_required',
        'name': f'{source.name} · ' + ('только редакционное использование' if editorial else 'требуется лицензия'),
        'url': source.terms,
        'restrictions': ['Требуется лицензия, охватывающая выбранный способ использования.'],
    }
    if editorial:
        licence['commercial_allowed'] = False
    return {'source': source.name, 'url': source.terms, 'license': licence, 'asset_id': asset_id,
            'provenance': 'official_catalog', 'evidence_scope': 'Совпадение ID карточки и опубликованного превью',
            'author': _stock_credit(page_url, page_data) if key in {'istock', 'getty'} else '',
            'notice': 'Проверьте тип лицензии в карточке и оформите её для нужного использования.'}
