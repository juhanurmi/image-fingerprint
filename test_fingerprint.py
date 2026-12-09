# SPDX-License-Identifier: GPL-3.0-only
"""Regression tests using synthetic images and loopback HTTP only."""
import hashlib
import io
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import settings
import metadata_fetcher as mf
import fingerprint_common as fc
import detect_websites_sharing_same_images as detect

# A deterministic synthetic BMP, comfortably larger than the minimum size.
image = Image.frombytes('RGB', (128, 128), bytes((i * 37 + i // 7) % 256 for i in range(128 * 128 * 3)))
buffer = io.BytesIO()
image.save(buffer, format='BMP')
PAYLOAD = buffer.getvalue()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == '/redirect':
            self.send_response(302)
            self.send_header('Location', '/gallery/index')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.path == '/gallery/index':
            body = b'<base href="/assets/"><img src="good"><img src="good#duplicate"><img src="ignore">'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
        elif self.path == '/small':
            body = PAYLOAD[:500]
            self.send_response(206)
            self.send_header('Content-Type', 'image/bmp')
            self.send_header('Content-Range', 'bytes 0-499/500')
        elif self.path.endswith('/ignore'):
            body = PAYLOAD
            self.send_response(200)
            self.send_header('Content-Type', 'image/bmp')
        else:
            if self.headers.get('Range') != 'bytes=0-10239':
                self.send_error(400)
                return
            body = PAYLOAD[:10240]
            self.send_response(206)
            self.send_header('Content-Type', 'image/bmp')
            self.send_header('Content-Range', f'bytes 0-{10240 if self.path == "/bad" else 10239}/{len(PAYLOAD)}')
            if self.path == '/gzip':
                self.send_header('Content-Encoding', 'gzip')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body if self.path != '/short' else body[:100])
        except (BrokenPipeError, ConnectionResetError):
            pass


class RegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        p = patch.multiple(settings, DATA_FOLDER=str(self.root / 'data'), ARCHIVE=[], TRUST_ENV=False)
        p.start()
        self.addCleanup(p.stop)

    def test_remote_local_equivalence(self):
        remote, data = mf.fetch_img(self.base + '/good', self.base)
        self.assertEqual(len(data), 10240)
        self.assertEqual(remote[fc.HASH_FIELD], hashlib.sha256(PAYLOAD[:10240]).hexdigest())
        path = self.root / 'image.bmp'
        path.write_bytes(PAYLOAD)
        self.assertTrue(mf.process_image_file(path, mf.MetadataIndex()))
        local = json.loads(fc.result_path(str(path)).read_text())[0]
        self.assertEqual(fc.fingerprint_key(local), fc.fingerprint_key(remote))
        self.assertEqual(local[fc.TAIL_FIELD], remote[fc.TAIL_FIELD])

    def test_ignored_range_not_read(self):
        with mf.request(self.base + '/ignore') as response:
            with patch.object(response.raw, 'read', side_effect=AssertionError('unexpected body read')):
                with self.assertRaises(mf.FetchError):
                    mf.image_from_response(response, self.base, self.base)

    def test_malformed_range_rejected(self):
        with self.assertRaises(mf.FetchError):
            mf.fetch_img(self.base + '/bad', self.base)

    def test_encoded_range_rejected(self):
        with self.assertRaises(mf.FetchError):
            mf.fetch_img(self.base + '/gzip', self.base)

    def test_truncated_response_rejected(self):
        with self.assertRaises(Exception):
            mf.fetch_img(self.base + '/short', self.base)

    def test_small_image_skipped(self):
        with self.assertRaises(mf.Skipped):
            mf.fetch_img(self.base + '/small', self.base)

    def test_redirect_base_and_retry_status(self):
        url = self.base + '/redirect'
        self.assertFalse(mf.download_image_metadata(url, mf.MetadataIndex()))
        records = json.loads(fc.result_path(url).read_text())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['url'], self.base + '/assets/good')
        self.assertFalse(mf.already_complete(url, False))
        self.assertEqual(len(list(fc.iter_records())), 1)

    def test_complete_status_and_force(self):
        url = self.base + '/good'
        self.assertTrue(mf.download_image_metadata(url, mf.MetadataIndex()))
        self.assertTrue(mf.already_complete(url, False))
        self.assertFalse(mf.already_complete(url, True))

    def test_legacy_and_v2_separate(self):
        new = mf.build_metadata('https://one.example/image', len(PAYLOAD), PAYLOAD[:10240])
        old = {fc.HASH_FIELD: new[fc.HASH_FIELD], 'url': 'https://two.example/image'}
        fc.atomic_json(self.root / 'data' / 'a.json', [new, old])
        self.assertNotEqual(fc.fingerprint_key(old), fc.fingerprint_key(new))
        self.assertFalse(detect.group_by_domain_sets(detect.load_hashes()))

    def test_hostnames(self):
        for url, expected in [('https://example.co.uk/a', 'example.co.uk'), ('https://EXAMPLE.org:443/a', 'example.org'), ('http://abc.onion:8080/', 'abc.onion'), ('http://localhost/', 'localhost'), ('http://[::1]:8000/', '::1'), ('/some/file.jpg', None)]:
            self.assertEqual(fc.hostname(url), expected)
        self.assertTrue(fc.is_onion('http://abc.onion:8080/'))

    def test_user_agent_and_proxy(self):
        with mf.get_session_for_url('http://abc.onion:8080/') as session:
            self.assertEqual(session.headers['User-Agent'], settings.USER_AGENT)
            self.assertEqual(session.proxies, settings.PROXIES[0])
            self.assertFalse(session.trust_env)
        with patch.object(settings, 'PROXIES', []):
            with self.assertRaises(mf.FetchError):
                mf.get_session_for_url('http://abc.onion/')

    def test_null_etag_no_match(self):
        index = mf.MetadataIndex()
        one = mf.build_metadata('https://a.example/one', len(PAYLOAD), PAYLOAD[:10240])
        two = mf.build_metadata('https://b.example/two', 50000, b'\x11' * 10240)
        with patch.object(mf.LOG, 'info') as log:
            index.compare_and_add(one, PAYLOAD[:10240], 'a')
            index.compare_and_add(two, b'\x11' * 10240, 'b')
            log.assert_not_called()

    def test_sample_match_and_invalid_hex(self):
        sample = bytes(range(128))
        index = mf.MetadataIndex()
        index._add({'url': 'https://a.example/', fc.TAIL_FIELD: sample.hex()}, 'archive')
        index._add({'url': 'https://bad.example/', fc.TAIL_FIELD: 'zz' * 128}, 'archive')
        prefix = b'x' * 200 + sample + b'y' * (10240 - 328)
        record = mf.build_metadata('https://b.example/', 50000, prefix)
        with self.assertLogs(mf.LOG, level='INFO') as logs:
            index.compare_and_add(record, prefix, 'new')
        self.assertIn('BYTE-SAMPLE MATCH', '\n'.join(logs.output))

    def test_detector_single_object_and_local_exclusion(self):
        record = mf.build_metadata('https://a.co.uk/img', len(PAYLOAD), PAYLOAD[:10240])
        fc.atomic_json(self.root / 'data' / 'a.json', record)
        fc.atomic_json(self.root / 'data' / 'b.json', [dict(record, url='https://b.co.uk/img'), dict(record, url='/local/file.bmp'), None])
        groups = detect.group_by_domain_sets(detect.load_hashes())
        self.assertEqual(len(groups), 1)
        self.assertEqual(next(iter(groups))[1], frozenset({'a.co.uk', 'b.co.uk'}))


if __name__ == '__main__':
    unittest.main()
