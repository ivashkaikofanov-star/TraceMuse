"""Bounded, read-only retrieval of public web pages and images."""

import http.client
import ipaddress
import socket
import ssl
import zlib
from email.utils import parsedate_to_datetime
from dataclasses import dataclass, field
from time import monotonic, time
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import getproxies, proxy_bypass

import httpx

from .config import settings
from .evidence import HTTP_HEADERS, _http_url

# These public publishers and CDNs can also be reached through an operator-configured proxy.
PROXY_HOSTS = frozenset({
    'backiee.com', 'www.backiee.com', 'blogger.googleusercontent.com', 'i.pinimg.com', 'www.pinterest.com',
    'au.pinterest.com', 'ca.pinterest.com', 'img.freepik.com', 'img.magnific.com',
    'www.magnific.com', 'www.freepik.com', 'iqtisadiyyat.az', 'www.goodfon.ru',
    'www.goodfon.com', 'images.pexels.com', 'www.pexels.com', 'images.unsplash.com',
    'unsplash.com', 'www.unsplash.com', 'www.flickr.com', 'live.staticflickr.com', 'commons.wikimedia.org',
    'upload.wikimedia.org', 'thumb.wikimedia.org', 'avatars.mds.yandex.net', 'creativecommons.org',
    'riamediabank.ru', 'www.riamediabank.ru', 'img.riamediabank.ru',
    'lori.ru', 'www.lori.ru', 'prv1.lori-images.net', 'prv2.lori-images.net',
    'www.coca-colacompany.com', 't3.ftcdn.net',
    'istockphoto.com', 'www.istockphoto.com', 'media.istockphoto.com',
    'gettyimages.com', 'www.gettyimages.com', 'media.gettyimages.com',
    'stock.adobe.com', 'as1.ftcdn.net', 'as2.ftcdn.net',
    'www.artic.edu', 'openaccess-cdn.clevelandart.org', 'cdn.pixabay.com',
    'images.metmuseum.org',
    'yandex.ru', 'www.yandex.ru', 'yandex.com', 'www.yandex.com', 'ya.ru',
})
REDIRECTS = {301, 302, 303, 307, 308}
HEADERS = {**HTTP_HEADERS, 'Accept-Encoding': 'gzip, identity'}
TRANSLATION_PREFIXES = tuple(ipaddress.IPv6Network(prefix) for prefix in ('64:ff9b::/96', '64:ff9b:1::/48'))


class FetchError(ValueError):
    def __init__(self, message, *, retry_after=0, transport=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.transport = transport or {}


def retry_after(value) -> float:
    try:
        if value.isascii() and value.isdecimal():
            return float(min(int(value), 86_400))
        return max(0, min(86_400, parsedate_to_datetime(value).timestamp() - time()))
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


@dataclass(frozen=True)
class PublicResponse:
    url: str
    content_type: str
    data: bytes
    link: str = ''
    transport: dict = field(default_factory=dict)


def public_url(value):
    parsed = _http_url(value)
    if not parsed or '@' in parsed.netloc:
        return None
    try:
        hostname = parsed.hostname.rstrip('.').encode('idna').decode('ascii')
        default = 443 if parsed.scheme == 'https' else 80
        if parsed.port not in {None, default} or '.' not in hostname or ':' in hostname:
            return None
        try:
            if not _global(ipaddress.ip_address(hostname)):
                return None
        except ValueError:
            pass  # DNS names and alternate address representations are checked at resolution.
    except (UnicodeError, ValueError):
        return None
    return urlunsplit((parsed.scheme, hostname, parsed.path or '/', parsed.query, ''))


def _global(address):
    if isinstance(address, ipaddress.IPv6Address):
        if (address.ipv4_mapped is not None or address.sixtofour is not None or address.teredo is not None
                or any(address in prefix for prefix in TRANSLATION_PREFIXES)):
            return False
    return address.is_global and not address.is_multicast and not address.is_reserved


def _addresses(hostname, port):
    resolved = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not resolved or any(not _global(ipaddress.ip_address(entry[4][0])) for entry in resolved):
        raise FetchError('адрес не относится к публичной сети')
    return list(dict.fromkeys(entry[4][0] for entry in resolved))


def _body(chunks, deadline, limit, encoding='identity'):
    data = bytearray()
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == 'gzip' else None
    received = 0
    try:
        for chunk in chunks:
            if monotonic() >= deadline:
                raise FetchError('истекло время проверки')
            received += len(chunk)
            if received > limit:
                raise FetchError('ответ превышает допустимый размер')
            if inflater:
                chunk = inflater.decompress(chunk, limit - len(data) + 1)
            if len(data) + len(chunk) > limit:
                raise FetchError('ответ превышает допустимый размер')
            data.extend(chunk)
        if inflater and not inflater.eof:
            raise FetchError('сайт вернул неполный gzip-ответ')
    except zlib.error as exc:
        raise FetchError('сайт вернул повреждённый gzip-ответ') from exc
    return bytes(data)


def _response(status, headers, chunks, deadline, limit):
    if status in REDIRECTS:
        location = headers.get('location', '')
        if not location:
            raise FetchError('переадресация без адреса')
        return location
    if not 200 <= status < 300:
        raise FetchError(f'сайт ответил HTTP {status}',
                         retry_after=(retry_after(headers.get('retry-after', '')) or 30 if status == 429
                                      else retry_after(headers.get('retry-after', '')) if status == 503 else 0),
                         transport={'http': status, 'content_type': headers.get('content-type', '').split(';', 1)[0][:80],
                                    'access_challenge': headers.get('cf-mitigated') == 'challenge'})
    content_type = headers.get('content-type', '').split(';', 1)[0].strip().lower()
    if content_type in {'text/html', 'application/xhtml+xml'}:
        limit = min(limit, 1_500_000)
    length = headers.get('content-length', '')
    if length.isascii() and length.isdecimal() and len(length) < 12 and int(length) > limit:
        raise FetchError('ответ превышает допустимый размер')
    encoding = headers.get('content-encoding', 'identity')
    encoding = encoding.lower()
    if encoding not in {'', 'identity', 'gzip'}:
        raise FetchError('сайт вернул неподдерживаемое кодирование')
    return content_type, _body(chunks, deadline, limit, encoding), headers.get('link', '')


def _fetch_direct(parsed, addresses, deadline, limit, transport):
    port = 443 if parsed.scheme == 'https' else 80
    target = quote(parsed.path, safe="/%:@!$&'()*+,;=-._~")
    if parsed.query:
        target += '?' + quote(parsed.query, safe="%:@!$&'()*+,;=/?-._~")
    factory = http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection
    last_error = None
    # Spread the remaining time across addresses so an unreachable first
    # IPv6 or IPv4 endpoint does not consume the entire connection budget.
    addresses = addresses[:3]
    for index, address in enumerate(addresses):
        timeout = min(settings.web_connect_timeout, (deadline - monotonic()) / (len(addresses) - index))
        if timeout <= 0:
            raise FetchError('истекло время проверки')
        connection = factory(parsed.hostname, port, timeout=timeout)
        # The socket connects only to the address already resolved and validated.
        # The HTTP Host header and HTTPS SNI still use the publisher's hostname.
        connection._create_connection = lambda *_args: socket.create_connection((address, port), timeout)
        try:
            started = monotonic()
            connection.connect()
            transport['connect_seconds'] = round(monotonic() - started, 3)
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise FetchError('истекло время проверки')
            connection.sock.settimeout(min(settings.web_read_timeout, remaining))
            connection.request('GET', target, headers=HEADERS)
            with connection.getresponse() as response:
                transport.update(http=response.status, header_seconds=round(monotonic() - started, 3))
                return _response(response.status, response.headers, iter(lambda: response.read1(32_768), b''),
                                 deadline, limit)
        except ssl.SSLCertVerificationError as exc:
            raise FetchError('не удалось проверить TLS-сертификат сайта', transport={'category': 'tls'}) from exc
        except ssl.SSLError as exc:
            raise FetchError('соединение TLS завершилось ошибкой', transport={'category': 'tls'}) from exc
        except (OSError, http.client.HTTPException) as exc:
            last_error = exc
        finally:
            connection.close()
    if isinstance(last_error, TimeoutError):
        raise FetchError('сайт не ответил вовремя', transport={'category': 'timeout'})
    category = 'connection_reset' if isinstance(last_error, (ConnectionResetError, http.client.RemoteDisconnected)) else 'connect'
    raise FetchError('не удалось установить соединение с сайтом', transport={'category': category})


def _route(parsed):
    host = parsed.hostname
    override = settings.web_route_overrides.get(host)
    if host not in PROXY_HOSTS and override is None:
        return 'direct', None
    mode = override or settings.web_route
    if mode == 'direct':
        return mode, None
    if mode == 'system':
        proxies = getproxies()
        use_proxy = (proxies.get(parsed.scheme) or proxies.get('all')) and not proxy_bypass(host)
        return ('system_proxy' if use_proxy else 'direct'), None
    proxy = settings.web_proxy_url.get_secret_value().strip()
    schemes = {'http', 'https'} if mode == 'http_proxy' else {'socks5', 'socks5h'}
    try:
        value = urlsplit(proxy)
        if (value.scheme in schemes and value.hostname and value.port is not None
                and value.path in {'', '/'} and not value.query and not value.fragment):
            return mode, proxy
    except ValueError:
        pass
    raise FetchError('нет подходящей настройки прокси для выбранного маршрута', transport={'category': 'configuration'})


def _fetch_proxy(url, proxy, deadline, limit, transport):
    remaining = min(settings.web_read_timeout, deadline - monotonic())
    if remaining <= 0:
        raise FetchError('истекло время проверки', transport={'category': 'timeout'})
    timeout = httpx.Timeout(remaining, connect=min(settings.web_connect_timeout, remaining))
    try:
        started = monotonic()
        with httpx.Client(headers=HEADERS, proxy=proxy, follow_redirects=False, timeout=timeout) as client:
            with client.stream('GET', url) as response:
                transport.update(http=response.status_code, header_seconds=round(monotonic() - started, 3))
                return _response(response.status_code, response.headers, response.iter_raw(), deadline, limit)
    except ImportError as exc:
        raise FetchError('для SOCKS5 требуется установить зависимости backend', transport={'category': 'configuration'}) from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        if 'CERTIFICATE_VERIFY_FAILED' in str(exc) or isinstance(exc.__cause__, ssl.SSLError):
            raise FetchError('не удалось проверить TLS на маршруте прокси', transport={'category': 'tls'}) from exc
        category = 'timeout' if isinstance(exc, httpx.TimeoutException) else 'connect'
        raise FetchError('не удалось получить ответ через прокси', transport={'category': category}) from exc


def fetch(url, deadline, limit):
    overall = monotonic()
    for redirects in range(4):
        url = public_url(url)
        if not url:
            raise FetchError('адрес не поддерживается')
        parsed = urlsplit(url)
        if deadline <= monotonic():
            raise FetchError('истекло время проверки', transport={'category': 'timeout'})
        transport = {'host': parsed.hostname, 'redirects': redirects}
        try:
            dns = monotonic()
            try:
                addresses = _addresses(parsed.hostname, 443 if parsed.scheme == 'https' else 80)
            except OSError as exc:
                raise FetchError('не удалось найти сетевой адрес сайта', transport={'category': 'dns'}) from exc
            transport['dns_seconds'] = round(monotonic() - dns, 3)
            mode, proxy = _route(parsed)
            transport['mode'] = mode
            if mode == 'direct':
                result = _fetch_direct(parsed, addresses, deadline, limit, transport)
            else:
                try:
                    result = _fetch_proxy(url, proxy, deadline, limit, transport)
                except FetchError as exc:
                    if mode != 'system_proxy' or exc.transport.get('category') not in {'connect', 'timeout'}:
                        raise
                    transport['mode'] = 'direct_after_network_error'
                    result = _fetch_direct(parsed, addresses, deadline, limit, transport)
        except FetchError as exc:
            exc.transport = transport | exc.transport | {'total_seconds': round(monotonic() - overall, 3)}
            if parsed.path == '/.within.website':
                exc.transport['access_challenge'] = True
            raise
        if isinstance(result, tuple):
            content_type, data, link = result
            return PublicResponse(url, content_type, data, link,
                                  transport | {'total_seconds': round(monotonic() - overall, 3)})
        redirected = urljoin(url, result)
        if parsed.scheme == 'https' and urlsplit(redirected).scheme != 'https':
            raise FetchError('сайт перенаправил на незащищённый адрес', transport=transport | {'category': 'redirect'})
        url = redirected
    raise FetchError('слишком много переадресаций')
