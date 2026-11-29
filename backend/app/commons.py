"""Verify exact files and known source cards against the public Wikimedia API."""

import re
from urllib.parse import urlencode

import httpx

from .evidence import (COMMONS_API, THUMBNAIL_HOSTS, CommonsQueryError, _catalog_meta, _commons_response,
                       _commons_title, _file_url, _http_url, _license, _pages, _plain, _query)
from .public_web import FetchError

IMAGE_INFO = 'sha1|extmetadata|url|mime|size|canonicaltitle'
EXACT_COMPLETED = {'empty', 'candidates', 'hash_confirmed', 'licence_rejected', 'licence_found', 'licence_confirmed'}
UNKNOWN_AUTHOR = {'unknown', 'own work', 'n/a', 'неизвестен', 'неизвестно', 'anonymous', 'see below', 'see author'}


def material(title, info):
    author = _plain(_catalog_meta(info, 'Attribution') or _catalog_meta(info, 'Artist'), 250)
    return {
        'title': title.removeprefix('File:'), 'url': _file_url(title),
        'author': '' if author.casefold().strip('. ') in UNKNOWN_AUTHOR else author,
        'license': _license(info), 'license_source': 'Wikimedia Commons',
        'description': _plain(_catalog_meta(info, 'ImageDescription'), 240),
        **({'media_url': info['url']} if _http_url(info.get('url'), host='upload.wikimedia.org') else {}),
    }


def exact(client, deadline, digest, *, query=_query):
    result = {'status': 'not_run', 'rows': 0, 'hash_matches': 0, 'licenses': 0, 'rejected': []}
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{40}', digest):
        return [], result | {'reason': 'missing_or_invalid_sha1'}
    try:
        answer = query(client, deadline, {'list': 'allimages', 'aisha1': digest, 'ailimit': 5, 'aiprop': IMAGE_INFO})
    except CommonsQueryError as exc:
        return [], result | {'status': exc.status, 'code': exc.code}
    except httpx.HTTPStatusError as exc:
        return [], result | {'status': 'http_error', 'http': exc.response.status_code}
    except (httpx.RequestError, OSError) as exc:
        return [], result | {'status': 'network_error', 'reason': type(exc).__name__}
    except (TypeError, ValueError, AttributeError):
        return [], result | {'status': 'unexpected_response'}
    rows = answer.get('allimages') if isinstance(answer, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return [], result | {'status': 'unexpected_response'}
    result.update(status='candidates' if rows else 'empty', rows=len(rows))
    matches = []
    for row in rows[:5]:
        title = row.get('canonicaltitle')
        if row.get('sha1') != digest or not isinstance(title, str) or not title.startswith('File:'):
            result['rejected'].append('sha1_or_title_mismatch')
            continue
        result['hash_matches'] += 1
        entry = material(title, row)
        if not entry['license'].get('kind'):
            result['rejected'].append('unsupported_or_missing_licence')
        else:
            result['licenses'] += 1
        matches.append(entry | {'match': 'Совпадение SHA-1 извлечённого изображения', 'match_kind': 'bytes'})
    if result['hash_matches']:
        result['status'] = 'licence_found' if result['licenses'] else 'licence_rejected'
    return matches, result


def image_info(page):
    entries = page.get('imageinfo')
    return entries[0] if isinstance(entries, list) and entries and isinstance(entries[0], dict) else {}


def media_urls(info):
    return [value for value in dict.fromkeys((info.get('thumburl'), info.get('url')))
            if any(_http_url(value, host=host) for host in THUMBNAIL_HOSTS)]


def card(url, deadline, read):
    title = _commons_title(url)
    if not title:
        return None
    params = {'action': 'query', 'format': 'json', 'redirects': 1, 'titles': title,
              'prop': 'imageinfo', 'iiprop': IMAGE_INFO, 'iiurlwidth': 960}
    answer = _commons_response(read(COMMONS_API + '?' + urlencode(params), deadline, 1_000_000).data)
    pages = _pages(answer)
    if not pages or not pages[0]['title'].startswith('File:') or not (info := image_info(pages[0])):
        raise FetchError('Commons API не вернул данные исходного файла')
    return info, material(pages[0]['title'], info)
