import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch
from urllib.request import Request

import requests
from urllib3.exceptions import ProtocolError

from http_client import ACTIVE_CLIENT, HttpClient, PROXY_ENV, Response, TransportError, open_url, run_network_cli, use_client, validate_proxy


class HttpClientTests(unittest.TestCase):
    def setUp(self):
        self.routes = {}
        self.seen = []
        routes, seen = self.routes, self.seen

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, dict(self.headers), time.monotonic()))
                status, headers, body = routes.get(self.path, (404, {}, b"not found"))
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_direct_requests_ignore_ambient_proxy_and_keep_tls_verification(self):
        self.routes["/ok"] = (200, {"Content-Type": "text/plain"}, b"hello")
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"}):
            with HttpClient() as client, client.open(Request(self.base + "/ok")) as response:
                self.assertFalse(client.session.trust_env)
                self.assertTrue(client.session.verify)
                self.assertEqual(response.read(2), b"he")
                self.assertEqual(response.read(), b"llo")
                self.assertEqual(response.geturl(), self.base + "/ok")
        self.assertEqual(self.seen[0][1]["Accept-Encoding"], "identity")

    def test_explicit_proxy_is_used_even_with_no_proxy_star(self):
        url = "http://origin.invalid/event"
        self.routes[url] = (200, {}, b"proxied")
        with patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}):
            with HttpClient(proxy=self.base) as client, client.open(Request(url)) as response:
                self.assertEqual(response.read(), b"proxied")
        self.assertEqual(self.seen[0][0], url)

    def test_socks_proxy_is_explicit_and_errors_never_fall_back_or_leak_secrets(self):
        proxy = "socks5h://user:proxy-secret@127.0.0.1:9"
        with HttpClient(proxy=proxy) as client:
            self.assertEqual(client.session.proxies, {"http": proxy, "https": proxy})
            with patch.object(client.session, "get", side_effect=requests.exceptions.ProxyError("proxy-secret API-secret")) as get:
                with self.assertRaises(TransportError) as caught:
                    client.open(Request("https://example.com/?key=API-secret"))
                get.assert_called_once()
                self.assertNotIn("secret", str(caught.exception))
                self.assertEqual(client.requests, 1)

    def test_redirects_share_the_rate_limit_and_cookies_are_not_replayed(self):
        self.routes["/redirect"] = (302, {"Location": "/ok", "Set-Cookie": "session=secret"}, b"")
        self.routes["/ok"] = (200, {}, b"ok")
        with HttpClient(interval=0.1) as client, client.open(Request(self.base + "/redirect")) as response:
            self.assertEqual(response.read(), b"ok")
            self.assertEqual(client.requests, 2)
        self.assertGreaterEqual(self.seen[1][2] - self.seen[0][2], 0.08)
        self.assertNotIn("Cookie", self.seen[1][1])

    def test_regulation_redirect_cookies_are_local_to_one_origin_and_one_chain(self):
        self.routes["/start"] = (302, {"Location": "/same", "Set-Cookie": "queue=pass; Path=/"}, b"")
        self.routes["/same"] = (302, {"Location": f"http://localhost:{self.server.server_port}/other"}, b"")
        self.routes["/other"] = (302, {"Location": self.base + "/back", "Set-Cookie": "unrelated=1; Path=/"}, b"")
        self.routes["/back"] = (200, {"Set-Cookie": "end=1"}, b"ok")
        with HttpClient() as client, use_client(client):
            with open_url(Request(self.base + "/start"), redirect_cookies=True) as response:
                self.assertEqual(response.read(), b"ok")
            self.assertFalse(client.session.cookies)
            with open_url(Request(self.base + "/back"), redirect_cookies=True):
                pass
        self.assertEqual([h.get("Cookie") for _, h, _ in self.seen], [None, "queue=pass", None, None, None])

    def test_cross_origin_redirect_does_not_forward_authorization(self):
        self.routes["/redirect"] = (302, {"Location": f"http://localhost:{self.server.server_port}/ok"}, b"")
        self.routes["/ok"] = (200, {}, b"ok")
        request = Request(self.base + "/redirect", headers={"Authorization": "secret", "Cookie": "secret"})
        with HttpClient() as client, client.open(request) as response:
            response.read()
        self.assertEqual(self.seen[0][1]["Authorization"], "secret")
        self.assertNotIn("Authorization", self.seen[1][1])
        self.assertNotIn("Cookie", self.seen[1][1])

    def test_unsafe_redirects_are_rejected_before_following(self):
        for location in ("file:///etc/passwd", "ftp://example.com/file", "https://user:secret@example.com/file"):
            self.routes["/redirect"] = (302, {"Location": location}, b"")
            with self.subTest(location=location), HttpClient() as client:
                with self.assertRaises(ValueError):
                    client.open(Request(self.base + "/redirect"))
                self.assertEqual(client.requests, 1)

    def test_redirect_without_location_and_loop_fail(self):
        self.routes["/missing"] = (302, {}, b"")
        self.routes["/loop"] = (302, {"Location": "/loop"}, b"")
        for path, count in (("/missing", 1), ("/loop", 11)):
            with self.subTest(path=path), HttpClient() as client:
                with self.assertRaises(TransportError):
                    client.open(Request(self.base + path))
                self.assertEqual(client.requests, count)

    def test_http_errors_are_returned_once_for_caller_validation(self):
        self.routes["/denied"] = (403, {}, b"denied")
        with HttpClient() as client, client.open(Request(self.base + "/denied")) as response:
            self.assertEqual(response.status, 403)
            self.assertEqual(response.read(), b"denied")
            self.assertEqual(client.requests, 1)

    def test_shared_context_is_used_by_all_extractor_open_url_aliases(self):
        self.routes["/ok"] = (200, {}, b"ok")
        with HttpClient(interval=0) as client, use_client(client):
            with open_url(Request(self.base + "/ok")) as response:
                response.read()
            with open_url(Request(self.base + "/ok")) as response:
                response.read()
            self.assertEqual(client.requests, 2)

    def test_standalone_open_url_reads_proxy_environment(self):
        url = "http://origin.invalid/standalone"
        self.routes[url] = (200, {}, b"proxied")
        with patch.dict(os.environ, {PROXY_ENV: self.base}):
            with open_url(Request(url)) as response:
                self.assertEqual(response.read(), b"proxied")
        self.assertEqual(self.seen[0][0], url)

    def test_network_cli_shares_proxy_and_paces_requests_including_redirects(self):
        self.routes["http://origin.invalid/redirect"] = (302, {"Location": "/ok"}, b"")
        self.routes["http://origin.invalid/ok"] = (200, {}, b"ok")

        def command():
            client = ACTIVE_CLIENT.get()
            self.assertEqual(client.proxy, self.base)
            self.assertEqual(client.interval, 1.0)
            for path in ("/redirect", "/ok"):
                with open_url(Request("http://origin.invalid" + path)) as response:
                    self.assertEqual(response.read(), b"ok")
            self.assertEqual(client.requests, 3)
            return 7

        with patch.dict(os.environ, {PROXY_ENV: self.base}):
            self.assertEqual(run_network_cli(command), 7)
        self.assertIsNone(ACTIVE_CLIENT.get())
        self.assertEqual(len(self.seen), 3)
        for earlier, later in zip(self.seen, self.seen[1:]):
            self.assertGreaterEqual(later[2] - earlier[2], 0.9)

    def test_network_cli_failure_restores_context_and_closes_session(self):
        def command():
            self.assertIsNotNone(ACTIVE_CLIENT.get())
            raise ValueError("extractor failed")

        with patch("http_client.requests.Session") as session:
            with self.assertRaisesRegex(ValueError, "extractor failed"):
                run_network_cli(command)
            session.return_value.close.assert_called_once()
        self.assertIsNone(ACTIVE_CLIENT.get())

    def test_network_cli_reuses_existing_pipeline_client(self):
        with HttpClient(interval=2) as client, use_client(client):
            with patch("http_client.HttpClient") as create:
                self.assertEqual(run_network_cli(lambda: ACTIVE_CLIENT.get()), client)
                create.assert_not_called()
            self.assertIs(ACTIVE_CLIENT.get(), client)

    def test_body_read_errors_are_redacted(self):
        raw = MagicMock()
        raw.raw.read.side_effect = ProtocolError("secret-url")
        with self.assertRaises(TransportError) as caught:
            Response(raw).read()
        self.assertNotIn("secret-url", str(caught.exception))

    def test_invalid_proxy_configuration_is_rejected_without_echoing_credentials(self):
        for proxy in ("", "http://user:secret@", "socks5h://user:secret@host:bad", "file:///secret", "http://host:80/path"):
            with self.subTest(proxy=proxy), self.assertRaises(ValueError) as caught:
                validate_proxy(proxy)
            self.assertNotIn("secret", str(caught.exception))
        self.assertIsNone(validate_proxy(None))

    def test_invalid_requests_are_rejected_before_network(self):
        with HttpClient() as client, patch.object(client.session, "get") as get:
            for request in (Request("file:///etc/passwd"), Request(self.base, data=b"body"), Request(self.base, method="HEAD")):
                with self.subTest(request=request), self.assertRaises(ValueError):
                    client.open(request)
            get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
