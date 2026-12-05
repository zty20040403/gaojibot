"""Host-only Discord file blobs and the shared file-delivery seam."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import mimetypes
import os
from pathlib import Path
import re
import stat
import uuid

from src.discord_api.http import Upload
from ...application.file_services import FileServices as SharedFileServices
from ...application.owned_sandbox import GenerationError, GenerationLimits, safe_filename
from ...delivery_types import SendOutcome
from ...platform_delivery.conversation_control import permitted

MAX_FILE_BYTES = 10 * 1024 * 1024
# VMHTTP's upload interface expects an expiry; local blobs have no remote TTL.
NO_REMOTE_EXPIRY = (1 << 63) - 1


class FileUploadError(GenerationError):
    pass


@dataclass(frozen=True)
class FileServiceConfig:
    private_directory: Path = field(repr=False)
    manager: object = field(repr=False)
    generation_enabled: bool = True
    generation_limits: GenerationLimits = GenerationLimits(max_file_bytes=MAX_FILE_BYTES)
    max_file_bytes: int = MAX_FILE_BYTES


def _mime(filename):
    return mimetypes.guess_type(filename)[0] or 'application/octet-stream'


def _scope(endpoint):
    return hashlib.sha256(endpoint.key.encode()).hexdigest()


@dataclass(frozen=True)
class UploadedFile:
    sha256: str
    path: str
    filename: str
    byte_size: int
    mime: str
    expires_at: int = NO_REMOTE_EXPIRY

    def descriptor(self):
        """JSON-serializable immutable-by-value manifest data; expiry is not stored."""
        return {k: getattr(self, k) for k in ('sha256', 'path', 'filename', 'byte_size', 'mime')}


class FileUploader:
    def __init__(self, directory):
        self.directory = Path(directory)

    async def close(self):
        pass

    def _directory(self, endpoint):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root = os.open(self.directory, flags)
        try:
            os.fchmod(root, 0o700)
            scope = _scope(endpoint)
            try:
                os.mkdir(scope, 0o700, dir_fd=root)
                os.fsync(root)
            except FileExistsError:
                pass
            directory = os.open(scope, flags, dir_fd=root)
            try:
                os.fchmod(directory, 0o700)
            except BaseException:
                os.close(directory)
                raise
            return directory
        finally:
            os.close(root)

    @staticmethod
    def _read(directory, name, size):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise FileUploadError('discord_file_blob_invalid')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                return stream.read(size + 1)
        finally:
            os.close(fd)

    def _store(self, endpoint, content, sha):
        directory = self._directory(endpoint)
        temp = '.' + uuid.uuid4().hex + '.tmp'
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, 'wb', closefd=False) as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(temp, sha, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                os.fsync(directory)
            except FileExistsError:
                existing = self._read(directory, sha, len(content))
                if existing != content:
                    raise FileUploadError('discord_file_blob_changed')
        finally:
            try:
                os.unlink(temp, dir_fd=directory)
            except FileNotFoundError:
                pass
            os.close(directory)

    async def upload(self, endpoint, content, filename, *, current=None):
        filename = safe_filename(filename)
        if type(content) is not bytes or not 0 < len(content) <= MAX_FILE_BYTES:
            raise FileUploadError('discord_file_size_invalid')
        if current is not None:
            await current()
        sha = hashlib.sha256(content).hexdigest()
        await asyncio.to_thread(self._store, endpoint, content, sha)
        if current is not None:
            await current()
        return UploadedFile(sha, f'{_scope(endpoint)}/{sha}', filename, len(content), _mime(filename))

    def read_uploaded(self, endpoint, descriptor):
        """Verify a frozen descriptor against its endpoint and return a Discord Upload."""
        if not isinstance(descriptor, dict) or set(descriptor) != {'sha256', 'path', 'filename', 'byte_size', 'mime'}:
            raise FileUploadError('discord_file_descriptor_invalid')
        sha, size = descriptor['sha256'], descriptor['byte_size']
        if (not isinstance(sha, str) or re.fullmatch(r'[0-9a-f]{64}', sha) is None
                or type(size) is not int or not 0 < size <= MAX_FILE_BYTES
                or descriptor['path'] != f'{_scope(endpoint)}/{sha}'):
            raise FileUploadError('discord_file_descriptor_invalid')
        try:
            filename = safe_filename(descriptor['filename'])
        except GenerationError:
            raise FileUploadError('discord_file_descriptor_invalid') from None
        if descriptor['mime'] != _mime(filename):
            raise FileUploadError('discord_file_descriptor_invalid')
        try:
            directory = self._directory(endpoint)
            try:
                content = self._read(directory, sha, size)
            finally:
                os.close(directory)
        except OSError:
            raise FileUploadError('discord_file_blob_unavailable') from None
        if len(content) != size or hashlib.sha256(content).hexdigest() != sha:
            raise FileUploadError('discord_file_blob_changed')
        return Upload(filename, content, descriptor['mime'])


class FileServices(SharedFileServices):
    def __init__(self, runtime, token, app):
        config = FileServiceConfig(Path(app.state_dir) / 'discord-files', app.sandbox_manager)
        super().__init__(runtime, token, config, uploader=FileUploader(config.private_directory),
                         max_file_bytes=MAX_FILE_BYTES, artifact_prefix='discordfile:')

    async def send_bytes(self, *, endpoint, requester, content, filename, logical_key, source_scope_key,
                         expires_at, source_native_message_id='', source_canonical_message_id=None,
                         turn_id=None, source_generation=None, current=None, defer=False,
                         purpose='requested_artifact', source_proof=None, job_request=None, check_transaction=None):
        filename = safe_filename(filename)
        if type(content) is not bytes or not 0 < len(content) <= min(MAX_FILE_BYTES, self.config.max_file_bytes):
            raise FileUploadError('discord_file_size_invalid')
        if self.runtime.sender is None:
            raise FileUploadError('discord_sender_unavailable')

        def check_route():
            with self.transaction() as cursor:
                self._account(cursor)
                if not self._route(cursor, endpoint, requester, len(content)):
                    raise FileUploadError('discord_file_not_admitted')
                if not permitted(cursor, endpoint, canonical=source_canonical_message_id, generation=source_generation):
                    raise FileUploadError('discord_conversation_stopped')

        await self.calls(check_route)
        uploaded = await self.uploader.upload(endpoint, content, filename, current=current or self._fence)

        def enqueue(cursor):
            self._account(cursor)
            if check_transaction is not None:
                check_transaction(cursor)
            return self.runtime.outbox.enqueue_media(
                self.token, endpoint=endpoint, requester=requester, filename=filename, sha256=uploaded.sha256,
                byte_size=uploaded.byte_size, mime=uploaded.mime, uploaded=uploaded, logical_key=logical_key,
                source_scope_key=source_scope_key, expires_at=expires_at,
                source_native_message_id=source_native_message_id,
                source_canonical_message_id=source_canonical_message_id, turn_id=turn_id,
                source_generation=source_generation, purpose=purpose, source_proof=source_proof,
                job_request=job_request, transaction_cursor=cursor)

        if defer:
            return lambda cursor: enqueue(cursor).delivery_ids[0]

        def enqueue_now():
            with self.transaction() as cursor:
                return enqueue(cursor)

        ref = await self.calls(enqueue_now)
        delivery_id = ref.delivery_ids[0]
        if not ref.created and job_request is not None:
            row = await self.calls(self.runtime.outbox.get, self.token, delivery_id)
            return SendOutcome(row['status'], row['wait_reason'] or '', delivery_id)
        return await self.runtime.sender.send_delivery(delivery_id)
