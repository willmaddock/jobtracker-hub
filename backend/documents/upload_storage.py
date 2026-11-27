"""Exact-key upload storage. No Storage.save renaming and no publication copies."""
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import os
import re
import stat
import time
from pathlib import Path
from django.core.files.storage import FileSystemStorage, default_storage
from .upload_validation import MAX_FILE, UploadError

KEY = re.compile(r'u/[0-9]+/[0-9]+/[a-f0-9]{32}\.[a-z]+(?:\.part)?$')


class StorageUncertain(Exception):
    """The caller must reconcile known identities, never blindly repeat a write."""


def checked_bytes(source, size, sha256, heartbeat=lambda: None):
    source.seek(0)
    digest, count = hashlib.sha256(), 0
    chunks = []
    while chunk := source.read(65536):
        count += len(chunk)
        if count > MAX_FILE or count > size:
            raise UploadError('staged_content_mismatch', 409)
        digest.update(chunk)
        chunks.append(chunk)
        heartbeat()
    if count != size or digest.hexdigest() != sha256:
        raise UploadError('staged_content_mismatch', 409)
    return b''.join(chunks)


class LocalUploadStorage:
    def __init__(self, storage):
        self.root = Path(storage.location).resolve()

    def path(self, key, create=False):
        if not KEY.fullmatch(key):
            raise StorageUncertain('Invalid internal object identity')
        # Refuse symlinked roots/parents; no user-controlled filename is used here.
        current = Path(self.root.anchor)
        for segment in self.root.parts[1:] + tuple(key.split('/')[:-1]):
            current = current / segment
            if create:
                try:
                    current.mkdir(mode=0o700)
                except FileExistsError:
                    pass
            if current.is_symlink() or not current.is_dir():
                raise StorageUncertain('Unsafe storage parent')
        return current / key.rsplit('/', 1)[1]

    @contextmanager
    def locked(self, key):
        p = self.path(key, create=True)
        fd = os.open(str(p) + '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise StorageUncertain('Object lock busy') from None
                    time.sleep(.01)
            yield p
        finally:
            os.close(fd)

    def inspect(self, attempt, heartbeat=lambda: None):
        try:
            path = self.path(attempt.object_key)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise StorageUncertain('Unsafe object')
            with os.fdopen(fd, 'rb', closefd=False) as source:
                checked_bytes(source, attempt.size, attempt.sha256, heartbeat)
            return {'inode': info.st_ino, 'device': info.st_dev, 'size': info.st_size}
        finally:
            os.close(fd)

    def write(self, attempt, source, heartbeat=lambda: None):
        raw = checked_bytes(source, attempt.size, attempt.sha256, heartbeat)
        with self.locked(attempt.object_key) as path:
            part = self.path(attempt.temporary_key)
            if path.exists() or part.exists():
                raise StorageUncertain('Attempt already has an external effect')
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, 'wb', closefd=False) as dest:
                    dest.write(raw)
                    dest.flush()
                    os.fsync(fd)
                heartbeat()
                # Hard-link is exclusive, atomic, and cannot choose an alternate name.
                os.link(part, path, follow_symlinks=False)
                part.unlink()
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                os.close(fd)
        return self.inspect(attempt, heartbeat)

    def read(self, attempt, heartbeat=lambda: None):
        path = self.path(attempt.object_key)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            with os.fdopen(fd, 'rb', closefd=False) as source:
                return checked_bytes(source, attempt.size, attempt.sha256, heartbeat)
        finally:
            os.close(fd)

    def retire(self, attempt):
        with self.locked(attempt.object_key) as path:
            for target in (path, self.path(attempt.temporary_key)):
                try:
                    info = target.lstat()
                    if not stat.S_ISREG(info.st_mode):
                        raise StorageUncertain('Unsafe cleanup target')
                    # Same key lock covers all writers and both final/partial markers.
                    if info.st_size:
                        target.unlink()
                except FileNotFoundError:
                    pass
                try:
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                except FileExistsError:
                    continue
                os.fsync(fd)
                os.close(fd)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            if path.stat().st_size or self.path(attempt.temporary_key).stat().st_size:
                raise StorageUncertain('Cleanup not verified')


class S3UploadStorage:
    def __init__(self, storage):
        self.storage = storage
        from botocore.config import Config
        config = storage.client_config.merge(Config(connect_timeout=5, read_timeout=5, retries={'total_max_attempts': 1}))
        self.client = storage._create_session().client('s3', region_name=storage.region_name,
            use_ssl=storage.use_ssl, endpoint_url=storage.endpoint_url, config=config, verify=storage.verify)
        self.bucket = storage.bucket_name
        # Fail closed with older SDKs/providers; actual provider behavior is a release gate.
        for operation, fields in [('PutObject', {'IfNoneMatch', 'ChecksumSHA256'}),
                                  ('DeleteObject', {'IfMatch', 'VersionId'})]:
            available = self.client.meta.service_model.operation_model(operation).input_shape.members
            if not fields <= set(available):
                raise StorageUncertain('Conditional storage unsupported')

    def key(self, key):
        if not KEY.fullmatch(key):
            raise StorageUncertain('Invalid internal object identity')
        return self.storage._normalize_name(key)

    def inspect(self, attempt, heartbeat=lambda: None):
        from botocore.exceptions import ClientError
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=self.key(attempt.object_key))
        except ClientError as error:
            if error.response['Error']['Code'] in {'NoSuchKey', '404', 'NotFound'}:
                return None
            raise StorageUncertain('Object read uncertain') from None
        body = response['Body']
        try:
            digest, count = hashlib.sha256(), 0
            while chunk := body.read(65536):
                count += len(chunk)
                if count > attempt.size or count > MAX_FILE:
                    raise StorageUncertain('Object mismatch')
                digest.update(chunk)
                heartbeat()
            if count != attempt.size or digest.hexdigest() != attempt.sha256:
                raise StorageUncertain('Object mismatch')
            return {k: response[k] for k in ['ETag', 'VersionId'] if k in response}
        finally:
            body.close()

    def write(self, attempt, source, heartbeat=lambda: None):
        raw = checked_bytes(source, attempt.size, attempt.sha256, heartbeat)
        params = self.storage.get_object_parameters(attempt.object_key)
        params.update(Bucket=self.bucket, Key=self.key(attempt.object_key), Body=raw,
                      IfNoneMatch='*', ChecksumSHA256=base64.b64encode(bytes.fromhex(attempt.sha256)).decode())
        # Never public, regardless of an accidentally configured default ACL.
        params.pop('ACL', None)
        self.client.put_object(**params)
        heartbeat()
        return self.inspect(attempt, heartbeat)

    def read(self, attempt, heartbeat=lambda: None):
        import io
        response = self.client.get_object(Bucket=self.bucket, Key=self.key(attempt.object_key))
        try:
            raw = response['Body'].read(MAX_FILE + 1)
        finally:
            response['Body'].close()
        return checked_bytes(io.BytesIO(raw), attempt.size, attempt.sha256, heartbeat)

    def retire(self, attempt):
        from botocore.exceptions import ClientError
        key = self.key(attempt.object_key)
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            if error.response['Error']['Code'] not in {'NoSuchKey', '404', 'NotFound'}:
                raise StorageUncertain('Cleanup probe uncertain') from None
            head = None
        if head and head['ContentLength']:
            params = {'Bucket': self.bucket, 'Key': key, 'IfMatch': head['ETag']}
            if head.get('VersionId'):
                params['VersionId'] = head['VersionId']
            self.client.delete_object(**params)
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=b'', IfNoneMatch='*')
        except ClientError as error:
            if error.response['Error']['Code'] not in {'PreconditionFailed', '412'}:
                raise StorageUncertain('Deny marker uncertain') from None
        head = self.client.head_object(Bucket=self.bucket, Key=key)
        if head['ContentLength']:
            raise StorageUncertain('Late content requires reconciliation')
        # Versioned stores may retain history. Do not certify physical erasure
        # without an environment-qualified version policy.
        if head.get('VersionId'):
            raise StorageUncertain('Versioned cleanup requires qualified retention policy')


def upload_storage():
    storage = default_storage
    if isinstance(storage, FileSystemStorage):
        return LocalUploadStorage(storage)
    from storages.backends.s3 import S3Storage
    if isinstance(storage, S3Storage):
        from django.conf import settings
        if not settings.DOCUMENT_UPLOAD_S3_QUALIFIED:
            raise StorageUncertain('S3 upload acceptance outstanding')
        return S3UploadStorage(storage)
    raise StorageUncertain('Upload storage adapter unavailable')
