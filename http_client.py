"""Shared HTTP transport: explicit optional proxy, verified TLS, no retries."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import math
import os
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import Request

import requests
from urllib3.exceptions import HTTPError as Urllib3Error


PROXY_ENV = "PORTUGAL_RUNNING_PROXY"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
ACTIVE_CLIENT = ContextVar("portugal_running_http_client", default=None)


class TransportError(OSError):
    """Transport failures deliberately omit URLs and proxy/API credentials."""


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
            raise TransportError(f"HTTP body read failed ({type(error).__name__})") from None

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
                raise TransportError(f"HTTP request failed ({type(error).__name__})") from None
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
