import hashlib
import json
import shutil
import tempfile
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from time import monotonic, time
from typing import BinaryIO
from uuid import UUID, uuid4

from PIL import Image

from .config import settings
from .build_info import runtime_build
from .db import connect, database_path
from .deepseek import analyze
from .rights import _assets, review_images
from .reverse_search import source_key, source_url
from .photo_license import CONFIRMED_MATCHES, merge_web_evidence
from .web_images import READ_ERRORS, _image, _match
from .evidence import check_legal, search_sources
from .extraction import ExtractionError, OriginalImages, SAFE_IMAGE_DECODERS, extract, jpeg_preview
from .image_report import public_image_review
from .visual_match import normalized

CHUNK_SIZE = 128 * 1024
MAX_FILES = 10


class AuditUnavailable(Exception):
    pass


def upload_directory() -> Path:
    database = database_path()
    directory = database.parent / 'uploads' / database.name
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def stored_file(storage_id: str) -> Path:
    return upload_directory() / f'{UUID(storage_id).hex}.bin'


def recover_uploads() -> None:
    directory = upload_directory()
    with connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        registered = {row[0] for row in conn.execute('SELECT storage_id FROM audits WHERE storage_id IS NOT NULL')}
        for file in directory.iterdir():
            if file.suffix not in {'.bin', '.deleted', '.part'} or not file.is_file() or file.is_symlink():
                continue
            try:
                if UUID(file.stem).hex != file.stem:
                    continue
            except ValueError:
                continue
            if file.suffix == '.deleted' and file.stem in registered:
                file.replace(file.with_suffix('.bin'))
            elif file.suffix != '.part' and file.stem not in registered:
                file.unlink(missing_ok=True)
            elif file.suffix == '.part':
                # Another process may be staging an upload before it opens a transaction.
                try:
                    if time() - file.stat().st_mtime > 24 * 60 * 60:
                        file.unlink(missing_ok=True)
                except FileNotFoundError:
                    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def display_filename(raw: str) -> str:
    name = raw.replace('\\', '/').rsplit('/', 1)[-1].strip()
    name = ''.join(character for character in name if character.isprintable())
    if not name or len(name) > 255:
        raise ExtractionError('Имя файла пустое или слишком длинное.')
    return name


def summary(row, result: dict) -> dict:
    created = row['created_at']
    if 'T' not in created and ' ' in created:
        created = created.replace(' ', 'T', 1) + '+00:00'
    return {
        'id': row['id'],
        **({'batch_id': row['batch_id']} if row['batch_id'] else {}),
        'filename': row['filename'],
        'status': row['status'],
        'created_at': created,
        'sha256': row['sha256'],
        'size_bytes': row['size_bytes'],
        'risk_level': result.get('assessment', {}).get('level', 'insufficient_data'),
        'format': result.get('extraction', {}).get('format'),
    }


def row_result(row) -> dict:
    try:
        result = json.loads(row['result_json'] or '{}')
    except (json.JSONDecodeError, TypeError):
        return {}
    return result if isinstance(result, dict) else {}


def list_audits() -> list[dict]:
    with connect() as conn:
        return [summary(row, row_result(row)) for row in conn.execute('SELECT * FROM audits ORDER BY id DESC')]


def get_audit(audit_id: int, *, diagnostic=False) -> dict | None:
    with connect() as conn:
        row = conn.execute('SELECT * FROM audits WHERE id = ?', (audit_id,)).fetchone()
    if row is None:
        return None
    result = row_result(row)
    if not result.get('extraction'):
        result = {
            'extraction': {'format': None, 'text': '', 'links': [], 'metadata': {}, 'images': [],
                           'warnings': ['Предыдущая версия не сохранила результаты извлечения.']},
            'sources': {'status': 'unavailable', 'items': [], 'warnings': []},
            'legal': {'status': 'unavailable', 'items': [], 'warnings': []},
            'ai': {'status': 'unavailable', 'warnings': []},
            'assessment': {'level': 'insufficient_data', 'confidence': 'insufficient_data',
                           'reason': 'В прежней записи нет структурированных результатов.',
                           'recommendations': ['Создайте новую проверку с исходным файлом.'],
                           'limitations': ['Предыдущая версия формата отчёта.']},
            'legacy_result': result,
        }
    review = result.get('image_review')
    if review and not diagnostic:
        result['image_review'] = public_image_review(review)
    if review and diagnostic:
        for item in review.get('items', []):
            item.pop('replacement', None)
            item.pop('replacements', None)
    ai = result.get('ai') or {}
    if ai.get('provider') == 'mai':
        ai['provider'] = 'custom'
        ai['provider_label'] = 'OpenAI-compatible'
        ai['warnings'] = [warning for warning in ai.get('warnings', []) if 'МАИ' not in warning]
    result.pop('legacy_result', None)
    if sources := result.get('sources'):
        sources['warnings'] = [warning for warning in sources.get('warnings', [])
                               if 'Локальный каталог логотипов охватывает' not in warning]
    return {**summary(row, result), 'result': result}


def get_batch(batch_id: str, *, diagnostic=False) -> dict | None:
    with connect() as conn:
        row = conn.execute('SELECT errors_json FROM audit_batches WHERE id = ?', (batch_id,)).fetchone()
        if not row:
            return None
        ids = conn.execute('SELECT id FROM audits WHERE batch_id = ? ORDER BY batch_position', (batch_id,)).fetchall()
    items = [item for record in ids if (item := get_audit(record['id'], diagnostic=diagnostic))]
    return {'batch_id': batch_id, 'items': items, 'errors': json.loads(row['errors_json'])}


def assessment(extraction: dict, sources: dict, legal: dict, intended_use: str) -> dict:
    candidates = sources.get('items', [])
    exact_terms = [item.get('license') or {} for item in candidates if item.get('method') == 'identical_image']
    commercial = intended_use in {'commercial', 'commercial_modified'}
    modified = intended_use in {'redistribute_modified', 'commercial_modified'}
    conflict = any((commercial and term.get('commercial_allowed') is False) or
                   (modified and term.get('derivatives_distribution_allowed') is False) for term in exact_terms)
    restrictions = any(term.get('commercial_allowed') is False or
                       term.get('derivatives_distribution_allowed') is False for term in exact_terms)
    attribution = any(term.get('attribution_required') is True or term.get('share_alike') is True
                      for term in exact_terms)
    freely_reusable = bool(exact_terms) and all(term.get('commercial_allowed') is True and
                                               term.get('derivatives_distribution_allowed') is True and
                                               term.get('attribution_required') is False and not term.get('restrictions')
                                               for term in exact_terms)
    legal_matches = any(item.get('status') == 'local_snapshot_match' for item in legal.get('items', []))
    brand_graphic = any(item.get('method') == 'brand_visual' for item in candidates)
    brand_mention = any(item.get('method') == 'brand_text' for item in candidates)
    standalone_image = extraction.get('format') in {'PNG', 'JPG', 'JPEG', 'WEBP'} and len(extraction.get('images', [])) == 1
    level = 'insufficient_data'
    reason = 'Собранных сведений недостаточно для оценки условий использования материала.'
    confidence = 'limited'
    risks = []
    recommendations = ['Подтвердите первоисточник и права на каждый материал, который планируете публиковать.']
    if conflict:
        level = 'high'
        reason = 'Для точного совпадения указано условие, которое может конфликтовать с выбранным использованием.'
        risks.append('Для выбранного использования может потребоваться отдельное разрешение.')
    elif restrictions or legal_matches:
        level = 'manual_review'
        reason = 'Обнаружены сведения об условиях использования или совпадения с записями правовых реестров. Их применимость зависит от контекста.'
    elif brand_graphic:
        level = 'manual_review'
        reason = 'Найдено сходство с образцом логотипа. Условия использования знака нужно проверять отдельно.'
    elif attribution:
        level = 'medium'
        reason = 'Лицензия точного совпадения предусматривает условия атрибуции или распространения производных работ.'
        risks.append('Публикация может требовать выполнения условий лицензии.')
    elif standalone_image and freely_reusable and not extraction.get('warnings'):
        level = 'low'
        reason = 'Для точной копии отдельного изображения заявлена открытая лицензия без ограничений на выбранное использование.'
    elif exact_terms:
        level = 'manual_review'
        reason = 'Найдено точное совпадение. Нужна проверка лицензии, полномочий автора и всех компонентов файла.'
    elif any(item.get('method') != 'brand_text' for item in candidates):
        recommendations.append('Откройте кандидаты и проверьте, относится ли найденное совпадение к вашему материалу.')
    if restrictions:
        risks.append('Каталог указывает ограничения на коммерческое использование или изменение кандидата.')
        recommendations.append('Сверьте коммерческие условия и разрешение на изменения на странице исходного ресурса.')
    if legal_matches:
        risks.append('В локальном снимке реестра найдено совпадение названия.')
        recommendations.append('Сверьте название, дату и применимость требования по ссылке на официальный реестр.')
    if exact_terms:
        recommendations.append('Откройте найденный материал и сверьте условия из каталога с заявлением правообладателя.')
    if brand_graphic:
        risks.append('Условия использования найденных логотипов не установлены.')
        recommendations.append('Сверьте найденные обозначения с правилами бренда для вашего сценария использования.')
    if brand_mention:
        recommendations.append('Для публикации отдельно проверьте происхождение материала и права на фотографии и иллюстрации.')
    if not risks and level != 'low':
        risks.append('Условия использования всего материала не подтверждены.')
    limitations = [
        'Правовой статус, применимость ограничений и необходимость маркировки оцениваются по конкретному контексту.',
        'Метаданные и каталожные совпадения требуют подтверждения происхождения и полномочий правообладателя.',
        'Поиск охватывает доступные индексы и публичные ссылки. Для водяных знаков можно использовать локальный OCR.',
    ]
    if extraction.get('warnings'):
        limitations.append('Извлечение выполнено с замечаниями. Подробности есть в блоке извлечения.')
    return {'level': level, 'reason': reason, 'confidence': confidence, 'risks': risks,
            'recommendations': recommendations, 'limitations': limitations}


def run_audit(stream: BinaryIO, raw_filename: str, online_search: bool, ai_analysis: bool,
              intended_use: str = 'unspecified', reverse_search: bool | None = None, *,
              reference: tuple[str, list[str | dict]] | None = None,
              batch_id: str | None = None, batch_position: int | None = None, use_cache: bool = True,
              progress=None) -> dict:
    started = monotonic()
    filename = display_filename(raw_filename)
    limit = settings.max_upload_mb * 1024 * 1024
    digest = hashlib.sha256()
    size = 0
    storage_id = uuid4().hex
    target = stored_file(storage_id)
    pending = target.with_suffix('.part')
    try:
        with pending.open('xb') as output:
            while chunk := stream.read(CHUNK_SIZE):
                size += len(chunk)
                if size > limit:
                    raise ExtractionError(f'Размер файла превышает {settings.max_upload_mb} МиБ.')
                digest.update(chunk)
                output.write(chunk)
        if not size:
            raise ExtractionError('Файл пуст.')
        sha256 = digest.hexdigest()
        previews = {}
        reverse_enabled = online_search and reverse_search is not False
        with (OriginalImages() if online_search else nullcontext()) as original_images:
            extracted = extract(pending, filename, previews=previews, original_images=original_images)
            extracted_at = monotonic()
            image_review = review_images(extracted, intended_use, online_search, ai_analysis,
                                         previews if reverse_enabled else None, report_previews=previews,
                                         reference=reference, original_images=original_images, use_cache=use_cache,
                                         progress=progress)
        reviewed_at = monotonic()
        if progress:
            progress.update(phase='report')
        sources = search_sources(extracted, sha256, online_search, image_lookup=False)
        legal = check_legal(extracted)
        ai = analyze(extracted, sources, legal, ai_analysis, image_review=image_review)
        result = {'extraction': extracted, 'sources': sources, 'legal': legal, 'ai': ai, 'image_review': image_review,
                  'build': runtime_build(),
                  'timings': {'extraction_seconds': round(extracted_at - started, 3),
                              'image_review_seconds': round(reviewed_at - extracted_at, 3),
                              'report_seconds': round(monotonic() - reviewed_at, 3)},
                  'assessment': assessment(extracted, sources, legal, intended_use),
                  'options': {'online_search': online_search, 'ai_analysis': ai_analysis, 'intended_use': intended_use}}
        if not use_cache:
            result['options']['use_cache'] = False
        if reverse_enabled:
            result['options']['reverse_search'] = True
        raw_result = json.dumps(result, ensure_ascii=False, allow_nan=False)
        with connect() as conn:
            audit_id = conn.execute(
                'INSERT INTO audits (filename, status, created_at, result_json, storage_id, sha256, size_bytes, batch_id, batch_position) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (filename, 'completed', utc_now(), raw_result, storage_id, sha256, size, batch_id, batch_position),
            ).lastrowid
            pending.replace(target)
            row = conn.execute('SELECT * FROM audits WHERE id = ?', (audit_id,)).fetchone()
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    finally:
        pending.unlink(missing_ok=True)
    return summary(row, result)


@contextmanager
def original(audit_id: int):
    # Copy while the row is protected against concurrent deletion. Processing and network calls happen after commit.
    with tempfile.TemporaryFile(dir=upload_directory()) as snapshot:
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT filename, storage_id FROM audits WHERE id = ?', (audit_id,)).fetchone()
            if row is None:
                raise KeyError(audit_id)
            if not row['storage_id']:
                raise AuditUnavailable('Исходный файл для этой записи не сохранён.')
            try:
                with stored_file(row['storage_id']).open('rb') as source:
                    shutil.copyfileobj(source, snapshot, CHUNK_SIZE)
            except FileNotFoundError as exc:
                raise AuditUnavailable('Исходный файл отсутствует в локальном хранилище.') from exc
        snapshot.seek(0)
        yield snapshot, row['filename']


@contextmanager
def _original_images(audit_id):
    with OriginalImages() as originals:
        with tempfile.TemporaryDirectory(dir=upload_directory()) as directory:
            path = Path(directory) / 'original'
            with original(audit_id) as (stream, filename), path.open('wb') as copy:
                shutil.copyfileobj(stream, copy, CHUNK_SIZE)
            previews = {}
            extracted = extract(path, filename, previews=previews, original_images=originals)
        yield extracted, previews, originals


def _image_from_audit(audit_id, image_id):
    with connect() as conn:
        row = conn.execute('SELECT result_json FROM audits WHERE id = ?', (audit_id,)).fetchone()
    if row is None:
        raise KeyError(audit_id)
    result = row_result(row)
    review = result.get('image_review') or {}
    previous = next((item for item in review.get('items', []) if item.get('id') == image_id), None)
    if previous is None:
        raise KeyError(image_id)
    return result, review, previous


def manual_search_image(audit_id, image_id):
    _, _, previous = _image_from_audit(audit_id, image_id)
    with _original_images(audit_id) as (extracted, previews, originals):
        asset = next((item for item in _assets(extracted) if item['id'] == image_id), None)
        if not asset or (previous.get('diagnostics') or {}).get('sha256', asset['sha256']) != asset['sha256']:
            raise AuditUnavailable('Изображение отсутствует в сохранённом исходном файле.')
        digest = asset['sha256']
        data = originals.get(digest)
    if data:
        try:
            with Image.open(BytesIO(data), formats=SAFE_IMAGE_DECODERS) as image:
                return jpeg_preview(normalized(image), 1440, quality=90)
        except READ_ERRORS:
            pass
    if data := previews.get(digest):
        return data
    raise AuditUnavailable('Изображение недоступно для скачивания.')


def retry_image(audit_id: int, image_id: str, *, use_cache: bool, reference_url: str | None = None) -> dict:
    result, review, previous = _image_from_audit(audit_id, image_id)
    if previous.get('source'):
        raise AuditUnavailable('Для этого изображения уже подтверждён источник.')

    reference = None
    image_reference = None
    if reference_url:
        image_reference = source_url(reference_url)
        if not image_reference:
            raise ExtractionError('Укажите публичную HTTP или HTTPS ссылку на страницу изображения.')
    elif linked := review.get('linked_check'):
        urls = [{'url': page['url'], 'slides': page.get('slides', [])} for page in linked.get('pages', []) if page.get('url')]
        if urls:
            reference = (linked.get('reference') or 'Ссылки исходной проверки', urls)

    options = result.get('options') or {}
    with _original_images(audit_id) as (extracted, previews, originals):
        attempts = review_images(extracted, options.get('intended_use', 'commercial'), True,
                                 bool(options.get('ai_analysis')), previews, report_previews=previews,
                                 reference=reference, original_images=originals, use_cache=use_cache,
                                 image_id=image_id, image_reference=image_reference)
    if not attempts.get('items'):
        raise AuditUnavailable('Изображение отсутствует в сохранённом исходном файле.')
    updated = attempts['items'][0]
    if image_reference and updated.get('source_check', {}).get('status') != 'confirmed':
        # A failed manual lookup should keep the verified copies and provenance hints already collected.
        prior = previous.get('diagnostics') or {}
        metadata = (prior.get('metadata') or {}).get('hints')
        if metadata:
            updated['diagnostics']['metadata'] = prior['metadata']
        if prior.get('ocr'):
            updated['diagnostics']['ocr'] = prior['ocr']
        updated['diagnostics']['pages'] = [*prior.get('pages', []), *updated['diagnostics'].get('pages', [])]
        for field in ('queue', 'queue_counts', 'raw_candidates', 'filtered_candidates', 'checked_candidates',
                      'pending_candidates', 'deferred_candidates', 'metadata_source_leads'):
            if field in prior:
                updated['diagnostics'][field] = prior[field]
        matches = {source_key(link['url']): link for link in previous.get('web_matches', []) if source_url(link.get('url'))}
        for link in updated.get('web_matches', []):
            key = source_key(link['url'])
            matches[key] = merge_web_evidence(matches.get(key), link)
        updated['web_matches'] = list(matches.values())
        updated['reverse_attempts'] = previous.get('reverse_attempts', [])
    elif not image_reference and previous.get('source_check'):
        updated['source_check'] = previous['source_check']
    if previous.get('source_evidence'):
        updated['source_evidence'] = previous['source_evidence']
    previous_hash = (previous.get('diagnostics') or {}).get('sha256')
    if previous_hash and previous_hash != updated['diagnostics']['sha256']:
        raise AuditUnavailable('Изображение в исходном файле изменилось. Создайте новую проверку.')

    with connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT * FROM audits WHERE id = ?', (audit_id,)).fetchone()
        if row is None:
            raise KeyError(audit_id)
        current = row_result(row)
        review = current['image_review']
        items = review['items']
        for index, item in enumerate(items):
            if item.get('id') != image_id:
                continue
            if item != previous:
                raise AuditUnavailable('Результат этой фотографии уже обновлён. Откройте текущий отчёт.')
            items[index] = updated
            break
        else:
            raise KeyError(image_id)
        review['checked'] = sum(item.get('search_status') == 'completed' for item in items)
        review['status'] = 'complete' if all(item.get('search_status') == 'completed' for item in items) else 'partial'
        conn.execute('UPDATE audits SET result_json = ? WHERE id = ?',
                     (json.dumps(current, ensure_ascii=False, allow_nan=False), audit_id))
    return get_audit(audit_id)


def record_source_evidence(audit_id, image_id, photo, document):
    _, _, previous = _image_from_audit(audit_id, image_id)
    if previous.get('source'):
        raise AuditUnavailable('Для этого изображения уже подтверждён источник.')
    if not document.startswith(b'%PDF-'):
        raise ExtractionError('Загрузите документ об условиях использования в формате PDF.')
    with _original_images(audit_id) as (extracted, previews, originals):
        asset = next((item for item in _assets(extracted) if item['id'] == image_id), None)
        if not asset or (previous.get('diagnostics') or {}).get('sha256', asset['sha256']) != asset['sha256']:
            raise AuditUnavailable('Изображение отсутствует в сохранённом исходном файле.')
        local = originals.get(asset['sha256']) or previews.get(asset['sha256'])
    if not local:
        raise AuditUnavailable('Изображение недоступно для сверки.')
    try:
        reference = _image(photo)
        sample = _image(local)
        match = _match(asset, reference, sample['sample'], sample['visual'])
    except READ_ERRORS as exc:
        raise ExtractionError('Не удалось прочитать предоставленное изображение.') from exc
    if not match or match[1] not in CONFIRMED_MATCHES:
        raise ExtractionError('Предоставленное изображение отличается от изображения в проверке.')
    with connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT * FROM audits WHERE id = ?', (audit_id,)).fetchone()
        if row is None:
            raise KeyError(audit_id)
        current = row_result(row)
        item = next((entry for entry in current['image_review']['items'] if entry['id'] == image_id), None)
        if item != previous:
            raise AuditUnavailable('Результат этой фотографии уже обновлён. Откройте текущий отчёт.')
        item['source_evidence'] = {'status': 'provided_unverified', 'match': match[1],
                                   'photo_sha256': reference['sha256'],
                                   'document_sha256': hashlib.sha256(document).hexdigest()}
        conn.execute('UPDATE audits SET result_json = ? WHERE id = ?',
                     (json.dumps(current, ensure_ascii=False, allow_nan=False), audit_id))
    return get_audit(audit_id)


def delete_audit(audit_id: int) -> bool:
    removed = None
    try:
        with connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT storage_id FROM audits WHERE id = ?', (audit_id,)).fetchone()
            if row is None:
                return False
            if row['storage_id']:
                target = stored_file(row['storage_id'])
                if target.exists():
                    trash = target.with_suffix('.deleted')
                    target.replace(trash)
                    removed = target, trash
            conn.execute('DELETE FROM audits WHERE id = ?', (audit_id,))
    except BaseException:
        if removed:
            removed[1].replace(removed[0])
        raise
    if removed:
        removed[1].unlink(missing_ok=True)
    return True
