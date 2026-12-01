"""Run the optional Lens SDK in its own environment."""

import json
import os
import re
import sys
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlsplit

GOOGLE_HOST = re.compile(r'(?:^|\.)(?:google(?:\.com|\.[a-z]{2}(?:\.[a-z]{2})?)|gstatic\.com|googleusercontent\.com)$')
RESULT_HOSTS = {'www.google.com', 'lens.google.com', 'google.com'}
RESULT_MARKERS = re.compile(r'AF_initDataCallback|data-item-id|\bLBcIee\b|\bVisual matches\b|'
                            r'Визуальные совпадения|No (?:visual )?(?:matches|results) found', re.I)


def _is_publisher_link(url):
    try:
        parsed = urlsplit(url or '')
        host = parsed.hostname
    except ValueError:
        return False
    return bool(parsed.scheme in {'http', 'https'} and host and not parsed.username
                and (parsed.path.strip('/') or parsed.query)
                and not host.endswith('.google') and host != 'google' and not GOOGLE_HOST.search(host))


def _result_frame(frame, uploaded):
    address = urlsplit(frame.url)
    if address.hostname not in RESULT_HOSTS or address.path not in {'/search', '/visualmatches', '/v3/results'}:
        return None
    if not uploaded and not parse_qs(address.query).get('vsrid'):
        return None
    html = frame.content()
    return html if RESULT_MARKERS.search(html) else None


def _wait_for_publisher_matches(page, timeout_ms, poll_interval_ms, parse_html, details, browser_error):
    deadline = monotonic() + timeout_ms / 1000
    found = {}
    changed = monotonic()
    knowledge_graph = None
    while True:
        if details.get('access_status'):
            break
        seen_frames = 0
        for candidate in page.context.pages:
            for frame in candidate.frames:
                seen_frames += 1
                try:
                    html = _result_frame(frame, details.get('upload_seen'))
                except browser_error:
                    continue  # a frame can navigate or close between polls
                if html is None:
                    continue
                details['result_page'] = True
                matches, graph = parse_html(html)
                knowledge_graph = graph or knowledge_graph
                for match in matches:
                    if match.link not in found:
                        found[match.link] = match
                        changed = monotonic()
        details['pages_seen'] = max(details.get('pages_seen', 0), len(page.context.pages))
        details['frames_seen'] = max(details.get('frames_seen', 0), seen_frames)
        remaining_ms = (deadline - monotonic()) * 1000
        if remaining_ms <= 0 or len(found) >= 40 or (len(found) >= 1 and monotonic() - changed >= 2):
            break
        active = next(iter(page.context.pages), None)
        if active is None:
            break
        try:
            active.wait_for_timeout(min(poll_interval_ms, remaining_ms))
        except browser_error:
            continue
    return list(found.values())[:40], knowledge_graph


def search(path):
    try:
        from google_lens_pro import LensConfig, LensNetworkError, LensParseError, LensRateLimitError, LensScraper
        from google_lens_pro.config import UPLOAD_POLL_INTERVAL_MS
        from google_lens_pro.parser import LensParser
        from patchright.sync_api import Error as BrowserError
    except ImportError:
        return {'status': 'missing_dependency'}

    started = monotonic()
    details = {'sdk': version('google-lens-pro'), 'stage': 'browser_launch', 'result_page': False}
    # The parent terminates the whole invocation at its configured time limit.
    budget = min(90, max(20, int(os.environ.get('TRACEMUSE_LENS_BUDGET', '45'))))
    deadline = monotonic() + budget - 3
    saw_empty = False
    discarded = set()

    def parse_publisher_cards(html):
        nonlocal saw_empty
        LensParser.check_html(html)
        # Accept cards explicitly bound to the rendered results or structured payload.
        found = {}
        for extract in (LensParser.extract_from_dom_cards, LensParser.extract_from_af_init):
            for card in extract(html):
                if _is_publisher_link(card.link):
                    found.setdefault(card.link, card)
                else:
                    if len(discarded) < 200:
                        discarded.add(card.link)
        saw_empty |= bool(re.search(r'>\s*(?:No (?:visual )?matches found|No results found|'
                                    r'Ничего не найдено|Совпадений не найдено)\s*[.!]?\s*<', html, flags=re.I))
        details['publisher_records'] = max(details.get('publisher_records', 0), len(found))
        return list(found.values()), LensParser.extract_knowledge_graph(html)

    class PublisherLensScraper(LensScraper):
        @contextmanager
        def _browser_page(self):
            with super()._browser_page() as page:
                browser = page.context.browser
                if browser is not None:
                    details['browser'] = browser.version
                details['stage'] = 'start_page'

                def observe_request(request):
                    parsed = urlsplit(request.url)
                    if parsed.hostname in RESULT_HOSTS and request.method == 'POST' and 'upload' in parsed.path:
                        details['stage'] = 'upload'
                        details['upload_seen'] = True

                def observe_response(response):
                    parsed = urlsplit(response.url)
                    if (parsed.hostname in RESULT_HOSTS
                            and (response.request.resource_type == 'document' or 'upload' in parsed.path)):
                        details['http_status'] = response.status
                        details['host'] = parsed.hostname
                        if response.status in {403, 429}:
                            details['access_status'] = response.status

                def tracking(candidate):
                    candidate.on('framenavigated', lambda _: details.update(navigations=details.get('navigations', 0) + 1))
                    candidate.on('popup', lambda _: details.update(popups=details.get('popups', 0) + 1))

                context = page.context
                context.on('request', observe_request)
                context.on('response', observe_response)
                context.on('page', tracking)
                tracking(page)
                yield page

        @staticmethod
        def _wait_for_matches(page, timeout_ms):
            # The SDK's default DOM render timeout is shorter than the time
            # some uploads need. Use the remainder of the shared budget.
            remaining_ms = max(0, (deadline - monotonic()) * 1000)
            details['stage'] = 'publisher_cards'
            if details.get('access_status'):
                raise LensNetworkError('Google Lens denied access')
            matches, graph = _wait_for_publisher_matches(page, remaining_ms, UPLOAD_POLL_INTERVAL_MS,
                                                         parse_publisher_cards, details, BrowserError)
            if details.get('access_status'):
                raise LensNetworkError('Google Lens denied access')
            if not details['result_page']:
                details['stage'] = 'navigation_failed'
                raise LensParseError('The Lens results page was not reached')
            return matches, graph

    browser = os.environ.get('TRACEMUSE_LENS_BROWSER')
    config = LensConfig(use_saved_session=False, headless=True, timeout=max(8, min(18, budget // 3)),
                        executable_path=browser)
    try:
        result = PublisherLensScraper(config=config)._search_image_in_browser(path.read_bytes())
    except LensRateLimitError as exc:
        message = str(exc).lower()
        status = 'captcha' if any(word in message for word in ('captcha', 'unusual traffic', '/sorry/')) else 'rate_limited'
    except Exception as exc:
        message = str(exc).lower()
        if 'captcha' in message or '/sorry/' in message or 'unusual traffic' in message:
            status = 'captcha'
        elif 'err_cert_' in message or 'certificate_verify_failed' in message:
            status = 'certificate_error'
        elif details.get('access_status') in {403, 429}:
            status = 'access_limited'
        elif 'executable doesn\'t exist' in message or 'install chromium' in message or 'playwright install' in message:
            status = 'not_configured'
        elif isinstance(exc, LensNetworkError) or 'err_connection_' in message or 'timeout' in message:
            status = 'network_error'
        elif isinstance(exc, LensParseError):
            status = 'no_usable_results' if details['result_page'] else 'navigation_failed'
        else:
            status = 'unavailable'
    else:
        matches = [{'title': item.title, 'url': item.link, 'thumbnail': item.thumbnail}
                   for item in result.visual_matches[:40]]
        status = 'found' if matches else 'no_results' if saw_empty else 'no_usable_results'
        return {'status': status, 'matches': matches, 'details': {**details, 'discarded': len(discarded),
                                                                  'seconds': round(monotonic() - started, 3)}}
    return {'status': status, 'details': {**details, 'seconds': round(monotonic() - started, 3)}}


if __name__ == '__main__':
    print(json.dumps(search(Path(sys.argv[1])), ensure_ascii=True))
