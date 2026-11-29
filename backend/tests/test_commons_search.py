from time import monotonic

import httpx
import pytest

from app import commons


@pytest.mark.parametrize(('body', 'expected'), [
    ({'error': {'code': 'badvalue', 'info': 'unexpected reply'}}, 'api_error'),
    ({'batchcomplete': ''}, 'unexpected_response'),
    ({'query': {'pages': {}}}, 'unexpected_response'),
    ({'query': {'allimages': []}}, 'empty'),
])
def test_exact_query_distinguishes_absence_from_api_failures(body, expected):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))) as client:
        matches, detail = commons.exact(client, monotonic() + 1, 'a' * 40)
    assert matches == []
    assert detail['status'] == expected
    assert detail['rows'] == 0
    if expected == 'api_error':
        assert detail['code'] == 'badvalue'
