"""Shared public presentation of image checks, including older saved audits."""

import re
from typing import Literal, NotRequired, TypedDict

from .photo_license import CONFIRMED_MATCHES
from .public_web import public_url
from .reverse_search import source_url


class ImageCard(TypedDict):
    status: Literal['keep', 'credit', 'restricted', 'not_found', 'failed']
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


def _search_produced_evidence(item):
    diagnostics = item.get('diagnostics') or {}
    return (any(link.get('verification') in {'verified', 'possible'} for link in item.get('web_matches', []))
            or any(page.get('status') in {'matched', 'checked'} for page in diagnostics.get('pages', []))
            or any(attempt.get('status') in {'found', 'no_results'} for attempt in item.get('reverse_attempts', []))
            or diagnostics.get('commons') in {'checked', 'no_match', 'file_matched', 'licence_confirmed'})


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
            card['explanation'] = ' '.join(
                value for value in (rights.get('detail'), rights.get('changes'), rights.get('warning')) if value
            )
        elif item.get('search_status') in {'failed', 'disabled', 'not_started', 'budget_exhausted'} or (
            item.get('search_status') == 'partial' and not _search_produced_evidence(item)
        ) or (
            'search_status' not in item and item.get('failed') and item.get('reverse_search') == 'unavailable'
        ):
            card['status'] = 'failed'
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
