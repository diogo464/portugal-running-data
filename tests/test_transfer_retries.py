import contextlib
from email.utils import formatdate
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import requests
from PIL import Image
from urllib3.exceptions import ProtocolError

import http_client as http
from missing_resources import ResourceNotFound


spec = importlib.util.spec_from_file_location('sync_retry_test', Path(__file__).resolve().parents[1] / 'download-pages.py')
sync = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = sync
spec.loader.exec_module(sync)
URL = 'https://example.org/resource?key=private-key'


def response(status, body=b'', **headers):
    r = MagicMock(status_code=status, url=URL)
    r.headers = headers
    # Response.read also supplies the urllib3-only decode_content argument.
    stream = io.BytesIO(body)
    r.raw.read.side_effect = lambda size, decode_content: stream.read(size)
    return r


class RetryTests(unittest.TestCase):
    def setUp(self):
        contexts = contextlib.ExitStack()
        self.addCleanup(contexts.close)
        stack = contexts.enter_context
        self.client = stack(http.HttpClient(proxy='socks5h://127.0.0.1:99'))
        stack(http.use_client(self.client))
        stack(http.retry_transient_downloads())
        self.get = stack(patch.object(self.client.session, 'get'))
        self.sleep = stack(patch.object(http.time, 'sleep'))
        self.log = stack(contextlib.redirect_stderr(io.StringIO()))
        self.directory = Path(stack(tempfile.TemporaryDirectory()))
        self.stages = sync.extractors()

    def fetch(self):
        return sync.fetch_document(self.client, URL, 500, {'text/html'})

    def test_recovers_with_paced_replays_and_closes_transient_responses(self):
        unavailable = response(503)
        self.get.side_effect = [requests.ConnectionError('private-key'), unavailable, response(200, b'ok')]
        self.assertEqual(self.fetch(), b'ok')
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [2, 4])
        self.assertEqual(self.client.requests, 3)
        unavailable.close.assert_called_once()
        self.assertTrue(all(c.args[0] == URL for c in self.get.call_args_list))
        self.assertEqual(self.client.session.proxies['https'], 'socks5h://127.0.0.1:99')
        self.assertNotIn('private-key', self.log.getvalue())

    def test_exhaustion_is_four_attempts_and_never_publishes_an_asset(self):
        self.get.side_effect = requests.ReadTimeout('private-key')
        with self.assertRaisesRegex(http.TransportError, 'ReadTimeout'):
            self.stages.regulations.download_regulations(self.directory, URL)
        self.assertEqual(self.get.call_count, 4)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [2, 4, 8])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_retry_after_overrides_backoff_but_long_wait_stops_immediately(self):
        with patch.object(http.time, 'time', return_value=1000):
            self.get.side_effect = [response(429, **{'Retry-After':'7'}),
                                    response(503, **{'Retry-After':formatdate(1012, usegmt=True)}),
                                    response(429, **{'Retry-After':'1000'})]
            with self.assertRaisesRegex(http.TransportError, 'Retry-After exceeds'):
                self.fetch()
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [7,12])
        self.assertEqual(self.get.call_count, 3)

    def test_optional_asset_policy_does_not_swallow_tls_proxy_or_length_errors(self):
        path = self.directory / 'data.json'
        path.write_text('{"image":"https://example.org/img", "regulations_url":"https://example.org/rules"}')
        for stage in (self.stages.images, self.stages.regulations):
            for failure in (requests.exceptions.SSLError('private-key'), requests.exceptions.ProxyError('private-key'),
                            response(200, b'x', **{'Content-Length': '123'})):
                with self.subTest(stage=stage.__name__, failure=type(failure).__name__):
                    self.get.side_effect = [failure]
                    deferred = MagicMock()
                    with self.assertRaises((ValueError, http.TransportError)):
                        stage.extract_file(path, on_connection_error=deferred)
                    deferred.assert_not_called()
                    self.assertEqual(list(self.directory.iterdir()), [path])

    def test_broken_stream_restarts_image_at_byte_zero_before_validation(self):
        png = io.BytesIO(); Image.new('RGB',(2,2)).save(png, format='PNG')
        data = png.getvalue()
        first = response(200)
        first.raw.read.side_effect = [b'partial first attempt', ProtocolError('private-key')]
        self.get.side_effect = [first, response(200, data, **{'Content-Type':'image/png'})]
        path, created = self.stages.images.download_image(self.directory, 'cover', URL)
        self.assertTrue(created)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(list(self.directory.iterdir()), [path])
        first.close.assert_called_once()
        self.sleep.assert_called_once_with(2)

    def test_permanent_errors_and_paid_lookups_do_not_retry(self):
        for failure, expected in ((requests.exceptions.SSLError('private-key'), http.TransportError),
                                  (response(403), ValueError), (response(404), ResourceNotFound),
                                  (response(200, b'x', **{'Content-Type':'application/json'}), ValueError)):
            self.get.reset_mock(); self.get.side_effect = [failure]
            with self.assertRaises(expected): self.fetch()
            self.assertEqual(self.get.call_count, 1)
        self.get.reset_mock(); self.get.side_effect = requests.ConnectionError('private-key')
        with self.assertRaises(self.stages.coordinates.GeocodingError):
            self.stages.coordinates.fetch_google_response({'address':'test','language':'pt'}, 'private-key')
        self.assertEqual(self.get.call_count, 1)
        self.sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()
