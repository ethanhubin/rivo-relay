"""Recoverable binary image staging. No chat operation is executed here."""
import hashlib
import io
import json
import os
import re
import threading
import time

from .codex.image_inputs import MAX_IMAGE_BYTES, validate_image
from .routes.common import ApiError

CHUNK_BYTES = 512 * 1024
CACHE_BYTES = 128 * 1024 * 1024
TTL = 24 * 3600


class ImageUploads:
    def __init__(self, workspace):
        self.directory = workspace / 'data' / 'image-uploads'
        self.lock = threading.Lock()
        self.active = set()

    def _prune(self):
        # One serving process owns the workspace. Exclude in-flight native writes
        # from cleanup; never delete the resulting native attachments.
        self.directory.mkdir(mode=0o700, exist_ok=True)
        used = count = 0
        cutoff = time.time() - TTL
        for path in self.directory.iterdir():
            if path.suffix not in ('.part', '.json', '.tmp'):
                continue
            stat = path.stat()
            if path.stem not in self.active and (stat.st_mtime < cutoff or path.suffix == '.tmp'):
                path.unlink()
            else:
                used += stat.st_size
                count += 1
        return used, count

    def _part(self, key):
        return self.directory / (key + '.part')

    def receive(self, owner, resource, target, query, raw, upload):
        def field(name):
            values = query.get(name, [])
            if len(values) != 1:
                raise ApiError(400, 'invalid_upload', '图片上传参数不完整')
            return values[0]

        digest, mime = field('sha256'), field('mime')
        size, offset = int(field('size')), int(field('offset'))
        if (not re.fullmatch('[0-9a-f]{64}', digest) or mime not in ('image/jpeg', 'image/png', 'image/webp')
                or not 0 < size <= MAX_IMAGE_BYTES or len(raw) > CHUNK_BYTES
                or (raw and not 0 <= offset <= size - len(raw)) or (not raw and offset != -1)):
            raise ApiError(400, 'invalid_upload', '图片分片或校验信息无效')
        scope = json.dumps([owner, resource, target, mime, size, digest]).encode()
        key = hashlib.sha256(scope).hexdigest()
        part = self._part(key)
        receipt = part.with_suffix('.json')
        with self.lock:
            if key in self.active:
                raise ApiError(429, 'image_processing', '图片正在校验，请稍后重试')
            used, count = self._prune()
            if receipt.exists():
                return json.loads(receipt.read_text())
            current = part.stat().st_size if part.exists() else 0
            # A probe or a repeated/out-of-order chunk only reports the durable offset.
            if raw and offset == current:
                if current == 0 and len(raw) != min(size, CHUNK_BYTES):
                    raise ApiError(400, 'invalid_upload', '首个分片长度无效')
                if used + len(raw) > CACHE_BYTES or (count >= 2048 and not current):
                    raise ApiError(507, 'image_cache_full', '图片暂存空间不足，请稍后再试')
                with part.open('ab') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                current += len(raw)
            if current < size:
                return {'offset': current}
            self.active.add(key)
        try:
            data = part.read_bytes()
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                with self.lock:
                    part.unlink(missing_ok=True)
                raise ApiError(422, 'image_checksum', '图片校验失败，请重新发送')
            try:
                name = validate_image(data, mime)
            except Exception:
                with self.lock:
                    part.unlink(missing_ok=True)
                raise
            result = upload(target, name, io.BytesIO(data), size)
            response = {'type': 'localImage', 'path': result['path'], 'size': size, 'sha256': digest}
            # Publish before responding. A lost HTTP reply can now be reconciled
            # by an empty POST, even after the node has restarted.
            with self.lock:
                temp = receipt.with_suffix('.tmp')
                with temp.open('w') as stream:
                    json.dump(response, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, receipt)
                part.unlink(missing_ok=True)
            return response
        finally:
            with self.lock:
                self.active.remove(key)
