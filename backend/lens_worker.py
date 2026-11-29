"""Run the optional Lens SDK in its own environment."""

import json
import os
import sys
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit


def _is_publisher_link(url):
    try:
        host = urlsplit(url or '').hostname
    except ValueError:
        return False
    return bool(host and host != 'ai.google' and not host.endswith('.ai.google'))


def _wait_for_publisher_matches(page, timeout_ms, poll_interval_ms, parse_html):
    deadline = monotonic() + timeout_ms / 1000
    while True:
        matches, knowledge_graph = parse_html(page.content())
        remaining_ms = (deadline - monotonic()) * 1000
        if matches or remaining_ms <= 0:
            return matches, knowledge_graph
        page.wait_for_timeout(min(poll_interval_ms, remaining_ms))


def search(path):
    try:
        from google_lens_pro import LensConfig, LensRateLimitError, LensScraper
        from google_lens_pro.config import UPLOAD_POLL_INTERVAL_MS
        from google_lens_pro.parser import LensParser
    except ImportError:
        return {'status': 'missing_dependency'}

    class PublisherParser(LensParser):
        skipped_service_links = False

        @classmethod
        def _dedupe_by_link(cls, matches):
            # Filter each strategy before the SDK decides it has found source
            # cards. A service link in the embedded data can arrive before them.
            publishers = [match for match in matches if _is_publisher_link(match.link)]
            cls.skipped_service_links |= len(publishers) != len(matches)
            return super()._dedupe_by_link(publishers)

    class PublisherLensScraper(LensScraper):
        @staticmethod
        def _wait_for_matches(page, timeout_ms):
            return _wait_for_publisher_matches(page, timeout_ms, UPLOAD_POLL_INTERVAL_MS, PublisherParser.parse_html)

    browser = os.environ.get('TRACEMUSE_LENS_BROWSER')
    config = LensConfig(use_saved_session=False, headless=True, timeout=8, executable_path=browser)
    try:
        result = PublisherLensScraper(config=config).search_file(path)
    except LensRateLimitError as exc:
        return {'status': 'captcha' if 'captcha' in str(exc).lower() else 'rate_limited'}
    except Exception as exc:
        message = str(exc).lower()
        if 'captcha' in message or '/sorry/' in message or 'unusual traffic' in message:
            return {'status': 'captcha'}
        if 'err_cert_' in message or 'certificate_verify_failed' in message:
            return {'status': 'certificate_error'}
        if 'executable doesn\'t exist' in message or 'install chromium' in message or 'playwright install' in message:
            return {'status': 'not_configured'}
        return {'status': 'unavailable'}
    matches = [{'title': item.title, 'url': item.link, 'thumbnail': item.thumbnail}
               for item in result.visual_matches[:40]]
    status = 'found' if matches else 'no_usable_results' if PublisherParser.skipped_service_links else 'no_results'
    return {'status': status, 'matches': matches}


if __name__ == '__main__':
    print(json.dumps(search(Path(sys.argv[1])), ensure_ascii=True))
