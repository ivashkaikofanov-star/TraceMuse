"""Run the optional Lens SDK in its own environment."""

import json
import os
import re
import sys
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit


def _is_publisher_link(url):
    try:
        parsed = urlsplit(url or '')
        host = parsed.hostname
    except ValueError:
        return False
    return bool(parsed.scheme in {'http', 'https'} and host and not parsed.username
                and (parsed.path.strip('/') or parsed.query)
                and not re.search(r'(?:^|\.)(?:ai\.google|google\.(?:com|[a-z]{2}(?:\.[a-z]{2})?)|gstatic\.com)$', host))


def _wait_for_publisher_matches(page, timeout_ms, poll_interval_ms, parse_html):
    deadline = monotonic() + timeout_ms / 1000
    found = {}
    changed = monotonic()
    knowledge_graph = None
    while True:
        matches, graph = parse_html(page.content())
        knowledge_graph = graph or knowledge_graph
        for match in matches:
            if match.link not in found:
                found[match.link] = match
                changed = monotonic()
        remaining_ms = (deadline - monotonic()) * 1000
        if remaining_ms <= 0 or len(found) >= 40 or (len(found) >= 3 and monotonic() - changed >= 2):
            return list(found.values())[:40], knowledge_graph
        page.wait_for_timeout(min(poll_interval_ms, remaining_ms))


def search(path):
    try:
        from google_lens_pro import LensConfig, LensNetworkError, LensParseError, LensRateLimitError, LensScraper
        from google_lens_pro.config import UPLOAD_POLL_INTERVAL_MS
        from google_lens_pro.parser import LensParser
    except ImportError:
        return {'status': 'missing_dependency'}

    started = monotonic()
    details = {'sdk': version('google-lens-pro'), 'stage': 'browser_launch'}
    # The parent terminates the whole invocation at its configured time limit.
    budget = min(90, max(20, int(os.environ.get('TRACEMUSE_LENS_BUDGET', '45'))))
    deadline = monotonic() + budget - 3
    saw_empty = False
    discarded = set()

    def parse_publisher_cards(html):
        nonlocal saw_empty
        LensParser.check_html(html)
        # The SDK normally stops at the first strategy with any result. Read all
        # three strategies so a partial payload cannot hide rendered cards.
        found = {}
        for extract in (LensParser.extract_from_dom_cards, LensParser.extract_from_af_init,
                        LensParser.extract_from_raw_html_regex):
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
                    if parsed.hostname in {'www.google.com', 'lens.google.com'} and 'upload' in parsed.path:
                        details['stage'] = 'upload'

                def observe_response(response):
                    parsed = urlsplit(response.url)
                    if (parsed.hostname in {'www.google.com', 'lens.google.com'}
                            and (response.request.resource_type == 'document' or 'upload' in parsed.path)):
                        details['http_status'] = response.status
                        details['host'] = parsed.hostname
                        if response.status in {403, 429}:
                            details['access_status'] = response.status

                page.on('request', observe_request)
                page.on('response', observe_response)
                yield page

        @staticmethod
        def _wait_for_matches(page, timeout_ms):
            # The SDK's default DOM render timeout is shorter than the time
            # some uploads need. Use the remainder of the shared budget.
            remaining_ms = max(0, (deadline - monotonic()) * 1000)
            details['stage'] = 'publisher_cards'
            details['result_page'] = 'vsrid=' in page.url
            if details.get('access_status'):
                raise LensNetworkError('Google Lens denied access')
            return _wait_for_publisher_matches(page, remaining_ms, UPLOAD_POLL_INTERVAL_MS, parse_publisher_cards)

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
        elif details.get('access_status') == 403:
            status = 'access_denied'
        elif details.get('access_status') == 429:
            status = 'rate_limited'
        elif 'executable doesn\'t exist' in message or 'install chromium' in message or 'playwright install' in message:
            status = 'not_configured'
        elif isinstance(exc, LensNetworkError) or 'err_connection_' in message or 'timeout' in message:
            status = 'network_error'
        elif isinstance(exc, LensParseError):
            status = 'parser_incompatible'
        else:
            status = 'unavailable'
    else:
        matches = [{'title': item.title, 'url': item.link, 'thumbnail': item.thumbnail}
                   for item in result.visual_matches[:40]]
        status = 'found' if matches else 'no_results' if saw_empty else 'parser_incompatible'
        return {'status': status, 'matches': matches, 'details': {**details, 'discarded': len(discarded),
                                                                  'seconds': round(monotonic() - started, 3)}}
    return {'status': status, 'details': {**details, 'seconds': round(monotonic() - started, 3)}}


if __name__ == '__main__':
    print(json.dumps(search(Path(sys.argv[1])), ensure_ascii=True))
