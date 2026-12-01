"""Commercial-use decisions for an image, based on the published licence evidence."""

SHARE_ALIKE = 'Производные работы распространяются на совместимых условиях ShareAlike'
CONFIRMED_MATCHES = frozenset({'bytes', 'pixels', 'transformed'})
MATCH_STRENGTH = {'bytes': 4, 'pixels': 3, 'transformed': 2, 'similar': 1}


def match_strength(record):
    return MATCH_STRENGTH.get(record.get('match_kind'), 0)


def merge_web_evidence(current, new):
    """Combine observations of one source while keeping terms bound to their media."""
    if not current:
        return new
    strongest = max((current, new), key=match_strength)
    weaker = new if strongest is current else current
    merged = {**weaker, **strongest}
    for field in ('source_leads', 'matched_media'):
        values = list(dict.fromkeys([*current.get(field, []), *new.get(field, [])]))
        if values:
            merged[field] = values[:12]
    if current.get('license_conflict') or new.get('license_conflict'):
        merged['license_conflict'] = True
    if strongest.get('media_url') != weaker.get('media_url'):
        for field in ('license_source', 'terms_url', 'terms', 'terms_failed', 'author', 'provenance', 'evidence_scope'):
            if field not in strongest:
                merged.pop(field, None)
    return merged


def merge_material(current, new):
    if not current:
        return new
    strongest = max((current, new), key=lambda item: (bool(item.get('license', {}).get('kind')), match_strength(item)))
    left, right = current.get('license', {}), new.get('license', {})
    distinct = (left.get('kind') and right.get('kind') and
                any(left.get(key) != right.get(key) for key in (
                    'kind', 'url', 'commercial_allowed', 'attribution_required', 'restrictions')))
    if current.get('license_conflict') or new.get('license_conflict') or distinct:
        return strongest | {'license_conflict': True}
    other = new if strongest is current else current
    if strongest.get('media_url') == other.get('media_url'):
        return {**other, **strongest, 'author': strongest.get('author') or other.get('author', '')}
    return strongest


def photo_credit(material: dict, modified: bool = False) -> str:
    licence = material['license']
    if licence.get('kind') == 'freepik_attribution':
        return f"Designed by Freepik. Источник: {material['url']}. Freepik License: {licence['url']}."
    author = f" — {material['author']}" if material['author'] else ''
    change = ' · Изображение изменено.' if modified else ''
    return f"«{material['title']}»{author}. Источник: {material['url']}. {licence['name']}: {licence['url']}.{change}"


def _decision(category, label, action, detail, *, warning='', changes=''):
    return {'category': category, 'label': label, 'action': action, 'detail': detail,
            'warning': warning, 'changes': changes}


def commercial_conditions(matches: list[dict], *, branded: bool, modified: bool) -> dict:
    exact = [item for item in matches if item['match_kind'] in CONFIRMED_MATCHES]
    if any(item.get('license_conflict') for item in exact):
        return _decision('unknown', 'Противоречивые сведения об изображении', 'unverified',
                         'У найденного изображения указаны противоречивые условия. Уточните их у правообладателя.')
    label = 'Условия не найдены или есть только перепечатка'
    if not exact:
        if branded:
            return _decision('unknown', label, 'unverified',
                             'Распознан логотип. Разрешение на использование изображения и товарного знака не установлено. Подпись его не заменяет.')
        return _decision('unknown', label, 'unverified',
                         'Разрешение на коммерческое использование не установлено. Подпись сама по себе его не даёт.')
    exact = [item for item in exact if item['license'].get('kind')] or exact
    source = exact[0]
    licence = source['license']
    kind = licence.get('kind')
    if not kind:
        return _decision('unknown', label, 'unverified',
                         'Изображение совпало, но источник не подтвердил условия коммерческого использования этого файла.',
                         warning='Для распознанного знака нужно отдельное основание использования.' if branded else '')
    if len({(item['author'], item['license'].get('kind'), item['license'].get('url'),
             tuple(item['license'].get('restrictions', []))) for item in exact}) > 1:
        return _decision('unknown', 'Противоречивые сведения об изображении', 'unverified',
                         'В найденных точных копиях указаны разные авторы или условия. Разрешение не установлено.')
    if kind == 'public_domain_mark':
        return _decision(kind, licence['name'], 'unverified',
                         'Каталог пометил файл как общественное достояние. Перед публикацией проверьте основание пометки для вашей юрисдикции.')
    if licence.get('commercial_allowed') is False:
        if kind == 'editorial_only':
            return _decision(kind, licence['name'], 'restricted',
                             'По условиям площадки для материала доступна редакционная лицензия. '
                             'Для рекламы и другого коммерческого использования требуется отдельное разрешение.')
        if kind == 'backiee_personal':
            return _decision(kind, licence['name'], 'restricted',
                             'Площадка разрешает личное некоммерческое использование. Для коммерческой публикации требуется разрешение правообладателя.')
        return _decision(kind, licence['name'], 'restricted',
                         'Лицензия не разрешает коммерческое использование. Нужно отдельное разрешение правообладателя.')
    if kind == 'paid_license_required':
        return _decision(kind, licence['name'], 'conditional',
                         'Проверьте доступный тип лицензии в карточке и оформите её для нужного использования. '
                         'Сохраните подтверждение приобретения.',
                         warning='Для защищённых знаков и изображённых людей могут потребоваться отдельные разрешения.')
    if branded:
        return _decision(kind, licence['name'], 'unverified',
                         'Условия на изображение найдены. Использование распознанного товарного знака требует отдельного основания; подписи для этого недостаточно.')
    if any(item != SHARE_ALIKE for item in licence.get('restrictions', [])):
        if kind == 'stock_download':
            return _decision(kind, licence['name'], 'conditional',
                             'Откройте карточку материала, скачайте его с подходящей лицензией и сохраните подтверждение. Для коммерческого использования нужна такая лицензия.')
        return _decision(kind, licence['name'], 'conditional',
                         'Источник указывает дополнительные ограничения. Готовая подпись сама по себе их не покрывает.',
                         warning=' '.join(item for item in licence['restrictions'] if item != SHARE_ALIKE))
    changes = ''
    if licence.get('share_alike'):
        changes = 'При публикации изменённой версии нужно соблюсти ShareAlike: использовать совместимую лицензию.'
    elif licence.get('derivatives_distribution_allowed') is False:
        changes = 'Для публикации изменённой версии нужно отдельное разрешение.'
    if changes and modified:
        return _decision(kind, licence['name'], 'conditional',
                         'Для изменённого изображения одной подписи недостаточно.', changes=changes)
    if licence.get('attribution_required') is True:
        if kind == 'freepik_attribution':
            return _decision(kind, licence['name'], 'credit',
                             'Скачайте материал по бесплатной лицензии Freepik, сохраните её и добавьте готовую подпись.')
        if not source['author']:
            return _decision(kind, licence['name'], 'unverified',
                             'Лицензия требует атрибуции, но подтверждённые данные для готовой подписи не найдены.', changes=changes)
        if kind == 'cc_by' and not modified:
            changes = 'Если отредактируете изображение, укажите изменения в подписи.'
        return _decision(kind, licence['name'], 'credit',
                         'Коммерческое использование разрешено при соблюдении лицензии. Добавьте готовую подпись.',
                         warning='Пропуск обязательной атрибуции нарушает условия лицензии; правообладатель может предъявить требования.',
                         changes=changes)
    if licence.get('attribution_required') is False:
        return _decision(kind, licence['name'], 'keep',
                         'По указанным условиям изображение можно оставить для коммерческого использования без обязательной подписи.',
                         warning=licence.get('usage_note', 'Условия источника относятся к изображению. Отдельные права на знаки, людей и другие объекты этим выводом не подтверждены.'))
    return _decision('unknown', label, 'unverified', 'Условия использования не подтверждены.')
