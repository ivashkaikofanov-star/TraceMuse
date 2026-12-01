"""Shared public presentation of image checks, including older saved audits."""

import re
from typing import Literal, NotRequired, TypedDict

from .photo_license import CONFIRMED_MATCHES, match_strength
from .public_web import public_url
from .reverse_search import source_key, source_url
from .stock_sources import card_from_clue, card_identity


class ImageCard(TypedDict):
    status: Literal['keep', 'credit', 'restricted', 'matched_unknown', 'metadata_hint', 'partial', 'not_found', 'failed']
    locations: list[str]
    id: NotRequired[str]
    image: str | None
    source_name: NotRequired[str]
    source_url: NotRequired[str]
    license_url: NotRequired[str]
    author: NotRequired[str]
    license: NotRequired[str]
    explanation: NotRequired[str]
    action: NotRequired[str]
    credit: NotRequired[str]
    source_check: NotRequired[dict]
    source_evidence: NotRequired[bool]
    headline: NotRequired[str]
    match_kind: NotRequired[str]
    match_label: NotRequired[str]
    media_url: NotRequired[str]
    candidate_url: NotRequired[str]
    agreement_url: NotRequired[str]
    asset_id: NotRequired[str]
    author_hint: NotRequired[str]
    author_origin: NotRequired[str]
    copyright_notice: NotRequired[str]
    search_status: NotRequired[str]
    provenance: NotRequired[str]
    alternatives: NotRequired[list[dict]]


def _location(value: str) -> str:
    parts = value.split(' · ')
    if parts[0] == 'Загруженное изображение':
        return ''
    parts = [part for part in parts if not re.fullmatch(r'изображение \d+', part)]
    if len(parts) > 1 and re.match(r'^(Слайд|Страница) \d+', parts[0]):
        parts[-1] = parts[-1].replace('по центру, посередине', 'по центру')
        parts[-1] = parts[-1].removesuffix(', посередине').replace(', ', ' ')
        parts[-1] = parts[-1].replace('снизу', 'внизу').replace('сверху', 'вверху').capitalize()
    return ' · '.join(parts)


MATCH_LABELS = {'bytes': 'Побайтовое (SHA-256)', 'pixels': 'По пикселям',
                'transformed': 'После изменения размера или обработки'}


def _partial_card(card, item):
    diagnostics = item.get('diagnostics') or {}
    hints = (diagnostics.get('metadata') or {}).get('hints') or {}
    matches = [match for match in item.get('web_matches', [])
               if match.get('match_kind') in CONFIRMED_MATCHES and source_url(match.get('url'))]
    matches.sort(key=lambda match: (match.get('provenance') == 'official_catalog',
                                    bool(match.get('asset_id')), match_strength(match),
                                    bool(match.get('author_hint') or match.get('author'))), reverse=True)
    match = matches[0] if matches else {}
    if match:
        match_label = MATCH_LABELS[match['match_kind']]
        if match['match_kind'] == 'bytes' and 'SHA-1' in (match.get('match') or ''):
            match_label = 'Побайтовое (SHA-1)'
        card.update(status='matched_unknown', headline='Изображение найдено. Условия не подтверждены.',
                    match_kind=match['match_kind'], match_label=match_label,
                    source_name=match.get('provider_hint') or match.get('publisher') or match.get('title') or 'Совпавшее изображение',
                    explanation=(item.get('rights') or {}).get('detail') or 'Подтверждена копия изображения.',
                    action='Откройте карточку материала или уточните условия у правообладателя.')
        if match.get('source_type') == 'direct_media':
            card['media_url'] = source_url(match.get('media_url') or match.get('url'))
            if match.get('provider_hint') and match.get('official_media'):
                card['source_name'] = f'{match["provider_hint"]} CDN'
        else:
            card['source_url'] = source_url(match.get('url'))
        if provenance := match.get('provenance'):
            card['provenance'] = provenance
        if agreement := public_url(match.get('agreement_url')):
            card['agreement_url'] = agreement
        alternatives = [{'url': source_url(other['url']), 'match_kind': other['match_kind']}
                        for other in matches[1:4]]
        if alternatives:
            card['alternatives'] = alternatives
    combined = {**hints, **(match.get('metadata_hints') or {})}
    if not card.get('agreement_url') and (agreement := public_url(combined.get('agreement_url'))):
        card['agreement_url'] = agreement
    ocr = diagnostics.get('ocr') or {}
    ocr_hints = [*ocr.get('hints', []), *(ocr.get('extended') or {}).get('hints', [])]
    ocr_assets = [hint for hint in ocr_hints if hint.get('kind') == 'asset_id']
    leads = [*match.get('source_leads', []), *combined.get('source_leads', [])]
    indexed_cards = {entry['url'] for entry in diagnostics.get('queue', [])
                     if 'indexed_filename' in entry.get('origins', [entry.get('reason')]) and card_identity(entry.get('url'))}
    ocr_cards = [(address, hint.get('support', 1)) for hint in ocr_assets
                 if (address := card_from_clue(hint['provider'], hint['id']))]
    leads.extend(url for url, _ in ocr_cards if url in indexed_cards)
    leads.extend(url for url, support in ocr_cards if support > 1)
    if len(indexed_cards) == 1:
        leads.extend(indexed_cards)
    leads.extend(url for url, _ in ocr_cards)
    leads = [clean for value in leads if (clean := source_url(value, reverse=True))
             and (card_identity(clean) or not re.search(r'\.(?:jpe?g|png|webp|gif|svg)(?:[?#]|$)', clean, re.I))]
    candidate = next((url for url in leads if card_identity(url)), next(iter(leads), None))
    if candidate:
        card['candidate_url'] = candidate
        target = source_key(candidate)
        unavailable = [page for page in diagnostics.get('pages', []) if source_url(page.get('url'))
                       and source_key(page['url']) == target and page.get('status') == 'unavailable']
        if match and unavailable:
            http = (unavailable[-1].get('transport') or {}).get('http')
            reason = f' (HTTP {http})' if http else ''
            card['explanation'] = f'Карточка материала недоступна{reason}. Индивидуальные условия не проверены.'
    identity = card_identity(candidate) if candidate else None
    ocr_ids = {hint['id'] for hint in ocr_assets}
    if asset_id := (match.get('asset_id') or combined.get('asset_id_hint') or (identity and identity[1])
                    or (next(iter(ocr_ids)) if len(ocr_ids) == 1 else None)):
        card['asset_id'] = asset_id
    if hint := match.get('author_hint') or combined.get('author_hint'):
        card['author_hint'] = hint
        card['author_origin'] = ('метаданные совпавшего файла' if match.get('author_hint')
                                 or (match.get('metadata_hints') or {}).get('author_hint') else 'метаданные файла')
    elif author := match.get('author'):
        card['author_hint'], card['author_origin'] = author, 'страница совпадения'
    elif author := next((entry.get('value') for entry in ocr_hints
                         if entry.get('kind') == 'author' and entry.get('value')), None):
        card['author_hint'], card['author_origin'] = author, 'OCR'
    if notice := combined.get('copyright_notice'):
        card['copyright_notice'] = notice
    if not match and any(card.get(key) for key in ('candidate_url', 'asset_id', 'author_hint', 'copyright_notice')):
        headline = ('Обнаружены авторские сведения.' if card.get('author_hint') or card.get('copyright_notice')
                    else 'Найдены сведения для проверки.')
        card.update(status='metadata_hint', headline=headline,
                    explanation='Изображение и применимые условия пока не подтверждены.',
                    action='Сверьте изображение и условия использования по карточке материала.')
    elif not match and item.get('search_status') in {'partial', 'budget_exhausted'}:
        card.update(status='partial', headline='Поиск выполнен частично.',
                    explanation='Часть источников осталась недоступной или не была проверена.',
                    action='Повторите поиск или укажите ссылку на источник.')
    elif not match and (item.get('search_status') in {'failed', 'disabled', 'not_started'}
                        or ('search_status' not in item and item.get('failed')
                            and item.get('reverse_search') == 'unavailable')):
        card['status'] = 'failed'


def image_cards(review: dict) -> list[ImageCard]:
    cards: list[ImageCard] = []
    for item in review.get('items', []):
        locations = dict.fromkeys(_location(value) for value in item.get('locations', []))
        card: ImageCard = {
            'status': 'not_found', 'locations': [value for value in locations if value],
            'image': item.get('original_preview'),
        }
        if item.get('id'):
            card['id'] = item['id']
        if item.get('search_status'):
            card['search_status'] = item['search_status']
        if source_check := item.get('source_check'):
            card['source_check'] = source_check
        if item.get('source_evidence'):
            card['source_evidence'] = True
        rights = item.get('rights') or {}
        source = item.get('source') or {}
        licence = source.get('license') or {}
        url = source_url(source.get('url'), reverse=True)
        if url and re.search(r'\.(?:jpe?g|png|webp|gif|avif|svg)(?:[?#]|$)', url, re.I) and '/wiki/File:' not in url:
            url = None
        action = rights.get('action')
        if (
            url and source.get('match_kind') in CONFIRMED_MATCHES and licence.get('kind')
            and rights.get('category') == licence['kind']
        ):
            if action == 'keep':
                card['status'], card['action'] = 'keep', 'Оставить исходное изображение без изменений.'
            elif action == 'credit' and item.get('credit'):
                card['status'], card['action'] = 'credit', 'Добавить подпись автора:'
                card['credit'] = item['credit']
            else:
                card['status'], card['action'] = 'restricted', 'Уточнить условия у источника или выбрать другое изображение.'
                if licence['kind'] in {'paid_license_required', 'stock_download'}:
                    card['action'] = 'Оформить подходящую лицензию и сохранить подтверждение.'
                elif licence['kind'] == 'editorial_only':
                    card['action'] = 'Для коммерческой публикации получить отдельное разрешение или заменить изображение.'
            card['source_name'] = source.get('license_source') or 'Страница материала'
            card['source_url'] = url
            card['license'] = licence.get('name') or rights.get('label', '')
            if terms := public_url(licence.get('url')):
                card['license_url'] = terms
            if author := source.get('author'):
                card['author'] = author
            for key in ('asset_id', 'match_kind', 'provenance'):
                if source.get(key):
                    card[key] = source[key]
            card['explanation'] = ' '.join(
                value for value in (rights.get('detail'), rights.get('changes'), rights.get('warning')) if value
            )
        else:
            _partial_card(card, item)
        cards.append(card)
    def placement(card: ImageCard):
        first = card['locations'][0] if card['locations'] else ''
        found = re.search(r'^(?:Слайд|Страница) (\d+)', first)
        direction = first.casefold()
        row = -1 if 'вверху' in direction else 1 if 'внизу' in direction else 0
        column = -1 if 'слева' in direction else 1 if 'справа' in direction else 0
        return (int(found[1]), row, column) if found else (0, 0, 0)

    return sorted(cards, key=placement)


def public_image_review(review: dict) -> dict:
    # Keep raw findings for the JSON diagnostic export. Older histories may still
    # have replacement previews in storage, so project only the current cards.
    return {**{key: review[key] for key in ('status', 'total', 'checked') if key in review},
            'cards': image_cards(review)}
