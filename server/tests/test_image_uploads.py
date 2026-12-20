import hashlib
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from relay_test_support.http import RelayHTTPFixture
from relay_test_support.gateway import GatewayFixture
from relay_test_support.media import png
from rivo_relay.image_uploads import CHUNK_BYTES, ImageUploads


class ResumableImageTests(RelayHTTPFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.raw = png() + bytes(CHUNK_BYTES)
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.uploads = []

        def upload(target, name, stream, size):
            self.uploads.append((target, name, stream.read(size)))
            return {'path': '/node/photo.png'}
        self.native.upload_project_attachment_stream = self.native.upload_attachment_stream = upload

    def chunk(self, offset=-1, raw=b'', *, target='threads/t', token=None, digest=None):
        url = (f'/v1/{target}/attachments/chunks?mime=image%2Fpng&size={len(self.raw)}'
               f'&sha256={digest or self.digest}&offset={offset}')
        return self.request('POST', url, raw=raw, token=token or self.token,
                            extra_headers={'Content-Type': 'application/octet-stream'})[:2]

    def test_lost_responses_duplicate_chunks_and_restart(self):
        self.assertEqual((200, {'offset': 0}), self.chunk())
        first = self.raw[:CHUNK_BYTES]
        for _ in range(2):
            self.assertEqual((200, {'offset': CHUNK_BYTES}), self.chunk(0, first))
        self.app.image_uploads = ImageUploads(self.app.config.workspace)
        self.assertEqual((200, {'offset': CHUNK_BYTES}), self.chunk())
        self.assertEqual([], self.uploads)
        final = self.chunk(CHUNK_BYTES, self.raw[CHUNK_BYTES:])
        self.app.image_uploads = ImageUploads(self.app.config.workspace)
        self.assertEqual(final, self.chunk())
        self.assertEqual(final, self.chunk(CHUNK_BYTES, self.raw[CHUNK_BYTES:]))
        self.assertEqual((200, {'type': 'localImage', 'path': '/node/photo.png',
                               'size': len(self.raw), 'sha256': self.digest}), final)
        self.assertEqual([('t', 'image.png', self.raw)], self.uploads)
        self.assertEqual([], self.native.sent)
        self.assertEqual((200, {'offset': 0}), self.chunk(target='projects/t'))
        self.assertEqual((200, {'offset': 0}), self.chunk(token=self._pair()['token']))

    def test_bad_chunk_hash_auth_limits_and_expiry(self):
        self.assertEqual(401, self.chunk(token='invalid')[0])
        self.assertEqual(413, self.chunk(0, self.raw)[0])
        self.assertEqual(400, self.chunk(digest='../invalid')[0])
        self.assertEqual((200, {'offset': 0}), self.chunk(42, b'x'))
        with patch('rivo_relay.image_uploads.CACHE_BYTES', 100):
            self.assertEqual(507, self.chunk(0, self.raw[:CHUNK_BYTES])[0])
        self.chunk(0, self.raw[:CHUNK_BYTES])
        self.assertEqual(422, self.chunk(CHUNK_BYTES, b'x' * (len(self.raw) - CHUNK_BYTES))[0])
        self.assertEqual((200, {'offset': 0}), self.chunk())
        self.chunk(0, self.raw[:CHUNK_BYTES])
        part = next(self.app.image_uploads.directory.glob('*.part'))
        os.utime(part, (1, 1))
        self.assertEqual((200, {'offset': 0}), self.chunk())
        self.assertFalse(part.exists())
        self.assertEqual([], self.uploads)

    def test_probe_during_native_write_does_not_start_second_write(self):
        started, release = threading.Event(), threading.Event()
        original = self.native.upload_project_attachment_stream
        def blocked(*args):
            started.set()
            release.wait(3)
            return original(*args)
        self.native.upload_project_attachment_stream = blocked
        target = 'projects/p'
        self.chunk(0, self.raw[:CHUNK_BYTES], target=target)
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.chunk, CHUNK_BYTES, self.raw[CHUNK_BYTES:], target=target)
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(429, self.chunk(target=target)[0])
            finally:
                release.set()
            self.assertEqual(pending.result(), self.chunk(target=target))
        self.assertEqual(1, len(self.uploads))




class ImageTunnelTests(GatewayFixture, unittest.IsolatedAsyncioTestCase):
    async def test_probe_and_multi_chunk_image_through_tls_gateway(self):
        class Origin(RelayHTTPFixture, unittest.TestCase):
            pass
        node = Origin()
        self.addCleanup(node.doCleanups)
        node.setUp()
        self.connector.local = 'http://127.0.0.1:' + str(node.port)
        received = []
        def write(target, name, stream, size):
            received.append(stream.read(size))
            return {'path': '/native/photo.png'}
        node.native.upload_attachment_stream = write
        raw = png() + bytes(5895957 - len(png()))
        digest = hashlib.sha256(raw).hexdigest()
        url = (self.url + '/v1/threads/t/attachments/chunks?mime=image%2Fpng'
               f'&size={len(raw)}&sha256={digest}&offset=')

        async def post(offset, data=b''):
            async with self.client.post(url + str(offset), data=data, headers={
                    'Authorization': 'Bearer ' + node.token, 'Content-Type': 'application/octet-stream'}) as response:
                result = await response.json()
                self.assertEqual(200, response.status, result)
                return result

        self.assertEqual({'offset': 0}, await post(-1))
        for offset in range(0, len(raw), CHUNK_BYTES):
            result = await post(offset, raw[offset:offset + CHUNK_BYTES])
            if offset + CHUNK_BYTES < len(raw):
                self.assertEqual({'offset': offset + CHUNK_BYTES}, result)
        self.assertEqual(result, await post(-1))
        self.assertEqual(digest, result['sha256'])
        self.assertEqual([raw], received)
        self.assertFalse(node.native.sent)
