"""Normalize untrusted provenance clues shared by originals and web copies."""

import re
from urllib.parse import urlsplit

from .evidence import _plain
from .public_web import public_url
from .stock_sources import PROVIDER_NAMES, STOCK_SOURCES, card_from_clue, provider_key

SUPPLIER_FIELDS = ('ImageSupplier', 'Credit', 'Source')
ID_FIELDS = ('ImageSupplierImageID', 'ObjectName', 'Identifier', 'Title')
URL_FIELDS = ('Source', 'WebStatement', 'License', 'Licensor', 'LicensorURL', 'CopyrightNotice',
              'Copyright', 'Rights', 'UsageTerms', 'ImageSupplier', 'Credit')
LABEL_FIELDS = ('Title', 'Description', 'ImageDescription', 'ObjectName', 'Caption-Abstract',
                'Creator', 'Artist', 'By-line', 'Credit', 'ImageSupplier', 'Licensor',
                'Identifier', 'ImageSupplierImageID', 'Source')
URL = re.compile(r'https?://[^\s<>"\x27]+', re.I)
DAMAGED = re.compile(r'(?:[ÐÑÃÂ][^\x00-\x7F\u0400-\u052F\s])+')
MARKERS = frozenset('ÐÑÃÂ')
LEGACY_CYRILLIC = re.compile(r'(?<!\w)[À-ÿ]{3,}(?!\w)')


def repair_mojibake(value):
    def replace(match):
        damaged = match[0]
        for encoding in ('cp1252', 'latin1'):
            try:
                restored = damaged.encode(encoding).decode('utf-8')
            except UnicodeError:
                continue
            if (all(char.isprintable() for char in restored)
                    and sum(char in MARKERS for char in restored) < sum(char in MARKERS for char in damaged)):
                return restored
        return damaged

    def replace_legacy(match):
        word = match[0]
        try:
            restored = word.encode('latin1').decode('cp1251')
        except UnicodeError:
            return word
        return restored if re.fullmatch(r'[А-Яа-яЁё]{3,}', restored) else word

    if not isinstance(value, str):
        return value
    return LEGACY_CYRILLIC.sub(replace_legacy, DAMAGED.sub(replace, value))


def metadata_values(value, depth=0):
    if depth > 3:
        return
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        if value := _plain(repair_mojibake(str(value)), 2048):
            yield value
    elif isinstance(value, (dict, list)):
        for child in (list(value.values()) if isinstance(value, dict) else value)[:16]:
            yield from metadata_values(child, depth + 1)


def _providers(values):
    found = {}
    for value in values:
        for part in re.split(r'\s*[/|;]\s*', value):
            if key := provider_key(part):
                found.setdefault(key, None)
    return list(found)


def _asset_hints(metadata, providers):
    def add_fields(provider, record, fields):
        for field in fields:
            for value in metadata_values(record.get(field)):
                if re.fullmatch(r'[0-9]{4,16}', value):
                    asset_id = value.lstrip('0')
                    if url := card_from_clue(provider, asset_id):
                        hints.setdefault((provider, asset_id), {
                            'provider': provider, 'id': asset_id, 'url': url,
                        })

    hints = {}
    for field in ('ImageSupplier', 'Licensor'):
        records = metadata.get(field)
        records = records if isinstance(records, list) else [records]
        for record in records[:12]:
            if isinstance(record, dict):
                names = [name for key in ('ImageSupplierName', 'LicensorName', 'Name', 'name')
                         for name in metadata_values(record.get(key))]
                if len(keys := _providers(names)) == 1:
                    add_fields(keys[0], record, ('ImageSupplierImageID', 'AssetID'))
    if len(providers) == 1:
        add_fields(providers[0], metadata, ID_FIELDS)
    return list(hints.values())


def metadata_hints(metadata):
    providers = _providers(value for field in (*SUPPLIER_FIELDS, 'Licensor')
                           for value in metadata_values(metadata.get(field)))
    assets = _asset_hints(metadata, providers)
    addresses = dict.fromkeys(entry['url'] for entry in assets)
    agreement = ''
    for field in URL_FIELDS:
        for value in metadata_values(metadata.get(field)):
            for raw in URL.findall(value):
                if not (url := public_url(raw.rstrip('.,;)]}'))):
                    continue
                parsed = urlsplit(url)
                if parsed.hostname == 'creativecommons.org':
                    continue
                for source in STOCK_SOURCES.values():
                    terms = urlsplit(source.terms)
                    if terms.hostname == parsed.hostname and terms.path.rstrip('/') == parsed.path.rstrip('/'):
                        agreement = source.terms
                        break
                else:
                    addresses.setdefault(url, None)
    result = {'source_leads': list(addresses)[:12], 'asset_hints': assets[:12]}
    if agreement:
        result['agreement_url'] = agreement
    if len(providers) == 1:
        result['provider_hint'] = PROVIDER_NAMES[providers[0]]
    if len(assets) == 1:
        result['asset_id_hint'] = assets[0]['id']
    author = next((value for field in ('Creator', 'By-line', 'Artist')
                   for value in metadata_values(metadata.get(field))), '')
    notice = next((value for field in ('Rights', 'CopyrightNotice', 'Copyright', 'UsageTerms')
                   for value in metadata_values(metadata.get(field))), '')
    if author:
        result['author_hint'] = author[:200]
    if notice:
        result['copyright_notice'] = notice[:400]
    return result
