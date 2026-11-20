"""Paced HTTP transport; only the updater opts into bounded download retries."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from functools import wraps
import math
import os
import sys
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import Request

import requests
from urllib3.exceptions import HTTPError as Urllib3Error, ProtocolError, ReadTimeoutError


PROXY_ENV = "PORTUGAL_RUNNING_PROXY"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
ACTIVE_CLIENT = ContextVar("portugal_running_http_client", default=None)


class TransportError(OSError):
    """Transport failures deliberately omit URLs and proxy/API credentials."""


class RetryAfterLimitError(TransportError):
    """Stop the pass rather than sending another request before the upstream deadline."""


class TransientTransferError(TransportError):
    def __init__(self, reason, retry_after=0):
        super().__init__(reason)
        self.retry_after = retry_after


class AssetDeferrableConnectionError(TransientTransferError):
    """A connection failure or timeout; only optional assets may be deferred."""


RETRY_DELAYS = (2, 4, 8)
MAX_RETRY_AFTER = 120
TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}
RETRY_DOWNLOADS = ContextVar("retry_downloads", default=False)


@contextmanager
def retry_transient_downloads():
    token = RETRY_DOWNLOADS.set(True)
    try:
        yield
    finally:
        RETRY_DOWNLOADS.reset(token)


def retry_after_seconds(value):
    if not value:
        return 0
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is not None:
            return max(0, when.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return 0


def check_download_status(response):
    if RETRY_DOWNLOADS.get() and response.status in TRANSIENT_STATUSES:
        raise TransientTransferError(f"HTTP status {response.status}", retry_after_seconds(response.headers.get('Retry-After')))


def retry_transfer(transfer):
    """Replay only the failed GET and its body, never a whole event or a paid lookup."""
    @wraps(transfer)
    def wrapped(*args, **kwargs):
        if not RETRY_DOWNLOADS.get():
            return transfer(*args, **kwargs)
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                return transfer(*args, **kwargs)
            except TransientTransferError as error:
                if error.retry_after > MAX_RETRY_AFTER:
                    raise RetryAfterLimitError(f"{error}; Retry-After exceeds {MAX_RETRY_AFTER}s") from None
                if attempt == len(RETRY_DELAYS):
                    raise
                delay = max(RETRY_DELAYS[attempt], error.retry_after)
                print(f"Download retry {attempt + 1}/{len(RETRY_DELAYS)} in {delay:g}s ({error})", file=sys.stderr, flush=True)
                time.sleep(delay)
    return wrapped


def transport_error(stage, error):
    transient = isinstance(error, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError,
                                   ProtocolError, ReadTimeoutError, ConnectionError, TimeoutError))
    permanent = isinstance(error, (requests.exceptions.SSLError, requests.exceptions.ProxyError))
    kind = TransientTransferError if transient and not permanent else TransportError
    if not permanent and isinstance(error, (requests.ConnectionError, requests.Timeout, ConnectionError,
                                             TimeoutError, ReadTimeoutError)):
        kind = AssetDeferrableConnectionError
    return kind(f"HTTP {stage} failed ({type(error).__name__})")


def validate_url(url: str) -> str:
    if not isinstance(url, str) or not url or any(c.isspace() or ord(c) < 32 for c in url):
        raise ValueError("Expected a nonempty HTTP(S) URL without whitespace/control characters")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("Expected an absolute HTTP(S) URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Embedded origin credentials are not supported")
    _ = parts.port
    return parts._replace(fragment="").geturl()


def validate_proxy(proxy: str | None) -> str | None:
    if proxy is None:
        return None
    try:
        parts = urlsplit(proxy)
        valid = (
            isinstance(proxy, str) and bool(proxy)
            and not any(c.isspace() or ord(c) < 32 for c in proxy)
            and parts.scheme in {"http", "https", "socks5", "socks5h"}
            and parts.hostname and parts.port and not parts.query and not parts.fragment
            and parts.path in {"", "/"}
        )
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise ValueError("Proxy must be an http(s):// or socks5(h):// URL with a host and port")
    return proxy


class Response:
    """Small urllib-compatible response adapter for the existing extractors."""

    def __init__(self, response, owner=None):
        self.response = response
        self.owner = owner
        self.status = response.status_code
        self.headers = response.headers

    def read(self, size=-1):
        try:
            return self.response.raw.read(None if size < 0 else size, decode_content=False)
        except (requests.RequestException, Urllib3Error, OSError) as error:
            raise transport_error("body read", error) from None

    def geturl(self):
        return self.response.url

    def close(self):
        try:
            self.response.close()
        finally:
            if self.owner is not None:
                self.owner.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class HttpClient:
    def __init__(self, proxy=None, interval=0.0, timeout=None):
        self.proxy = validate_proxy(proxy)
        if not math.isfinite(interval) or interval < 0:
            raise ValueError("Request interval must be finite and nonnegative")
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Request timeout must be finite and positive")
        self.interval = interval
        self.timeout = timeout
        self.next_request_at = 0.0
        self.requests = 0
        self.session = requests.Session()
        # Explicit configuration only: no netrc, inherited proxy, or NO_PROXY bypass.
        self.session.trust_env = False
        self.session.headers.clear()
        self.session.proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else {}

    def close(self):
        self.session.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def open(self, request: Request, timeout=30, *, redirect_cookies=False):
        # A cookie jar is private to one redirect chain, never another download.
        self.session.cookies.clear()
        try:
            return self._open(request, timeout, redirect_cookies)
        finally:
            self.session.cookies.clear()

    def _open(self, request: Request, timeout, redirect_cookies):
        url = validate_url(request.full_url)
        if request.get_method() != "GET" or request.data is not None:
            raise ValueError("Only GET requests without a body are supported")
        headers = {key: value for key, value in request.header_items() if key.lower() != "proxy-authorization"}
        if not any(key.lower() == "user-agent" for key in headers):
            headers["User-Agent"] = DEFAULT_USER_AGENT
        headers["Accept-Encoding"] = "identity"
        timeout = self.timeout if self.timeout is not None else timeout
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Request timeout must be finite and positive")
        for hop in range(11):
            delay = self.next_request_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.next_request_at = time.monotonic() + self.interval
            if not redirect_cookies:
                self.session.cookies.clear()
            self.requests += 1
            try:
                response = self.session.get(url, headers=headers, timeout=timeout, stream=True, allow_redirects=False)
            except requests.RequestException as error:
                raise transport_error("request", error) from None
            if response.status_code not in REDIRECT_STATUSES:
                return Response(response)
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise TransportError("Redirect without Location")
            if hop == 10:
                raise TransportError("Too many HTTP redirects")
            next_url = validate_url(urljoin(url, location))
            if urlsplit(next_url)[:2] != urlsplit(url)[:2]:
                self.session.cookies.clear()  # Also discard wide Domain cookies on origin change.
                headers = {key: value for key, value in headers.items() if key.lower() not in {"authorization", "cookie"}}
            url = next_url
        raise AssertionError("Unreachable redirect loop")


@contextmanager
def use_client(client):
    """Share one proxy/session/rate limiter across all pipeline stages."""
    token = ACTIVE_CLIENT.set(client)
    try:
        yield client
    finally:
        ACTIVE_CLIENT.reset(token)


def run_network_cli(command):
    """Give a standalone extractor one proxy-aware, rate-limited HTTP session."""
    if ACTIVE_CLIENT.get() is not None:
        return command()  # Embedded callers retain their shared pipeline client.
    with HttpClient(proxy=os.environ.get(PROXY_ENV), interval=1.0) as client, use_client(client):
        return command()


def open_url(request: Request, timeout=30, *, redirect_cookies=False):
    client = ACTIVE_CLIENT.get()
    if client is not None:
        return client.open(request, timeout=timeout, redirect_cookies=redirect_cookies)
    client = HttpClient(proxy=os.environ.get(PROXY_ENV))
    try:
        response = client.open(request, timeout=timeout, redirect_cookies=redirect_cookies)
        response.owner = client
        return response
    except BaseException:
        client.close()
        raise
