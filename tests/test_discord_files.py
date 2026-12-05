from contextlib import contextmanager
from dataclasses import FrozenInstanceError
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.discord_api.http import Upload
from src.plugins.ai_chat.adapters.discord.files import FileServices, FileUploadError, FileUploader, MAX_FILE_BYTES
from src.plugins.ai_chat.application.file_services import FileRuntime
from src.plugins.ai_chat.delivery_types import SendOutcome
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey

ACCOUNT = AccountKey('discord', 'TEST_APP', 'test')
ENDPOINT = EndpointKey(ACCOUNT, 'group', 'TEST_GUILD/TEST_CHANNEL')
OTHER = EndpointKey(ACCOUNT, 'private', 'TEST_DM')
ACTOR = ActorKey(ACCOUNT, 'user', '', 'TEST_USER')


class BlobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.uploader = FileUploader(Path(self.tmp.name) / 'blobs')

    async def test_upload_is_frozen_endpoint_scoped_and_reads_multipart(self):
        checks = []

        async def current():
            checks.append(True)

        uploaded = await self.uploader.upload(ENDPOINT, b'TEST bytes', 'test.txt', current=current)
        self.assertEqual(len(checks), 2)
        self.assertEqual(uploaded.sha256, hashlib.sha256(b'TEST bytes').hexdigest())
        self.assertEqual(uploaded.expires_at, (1 << 63) - 1)
        with self.assertRaises(FrozenInstanceError):
            uploaded.filename = 'changed'
        descriptor = uploaded.descriptor()
        self.assertEqual(self.uploader.read_uploaded(ENDPOINT, descriptor), Upload('test.txt', b'TEST bytes', 'text/plain'))
        with self.assertRaises(FileUploadError):
            self.uploader.read_uploaded(OTHER, descriptor)
        self.assertNotIn('TEST_GUILD', descriptor['path'])
        path = Path(self.tmp.name) / 'blobs' / descriptor['path']
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual((await self.uploader.upload(ENDPOINT, b'TEST bytes', 'other.txt')).path, uploaded.path)

    async def test_bad_descriptor_and_changed_blob_are_rejected(self):
        uploaded = await self.uploader.upload(ENDPOINT, b'abc', 'test.txt')
        descriptor = uploaded.descriptor()
        for change in ({'path': '../x'}, {'sha256': 'z' * 64}, {'byte_size': True},
                       {'filename': '../x'}, {'mime': 'text/html'}, {'extra': 1}):
            with self.subTest(change=change), self.assertRaises(FileUploadError):
                self.uploader.read_uploaded(ENDPOINT, descriptor | change)
        path = Path(self.tmp.name) / 'blobs' / descriptor['path']
        path.write_bytes(b'xyz')
        with self.assertRaises(FileUploadError):
            self.uploader.read_uploaded(ENDPOINT, descriptor)
        with self.assertRaises(FileUploadError):
            await self.uploader.upload(ENDPOINT, b'abc', 'test.txt')
        path.unlink()
        path.symlink_to(Path(self.tmp.name) / 'elsewhere')
        with self.assertRaises(FileUploadError):
            self.uploader.read_uploaded(ENDPOINT, descriptor)

    async def test_upload_rejects_bad_size_filename_and_cancelled_fence(self):
        for data, filename in ((b'', 'a'), (b'x' * (MAX_FILE_BYTES + 1), 'a'), (b'x', '../a')):
            with self.subTest(filename=filename, size=len(data)), self.assertRaises(ValueError):
                await self.uploader.upload(ENDPOINT, data, filename)

        async def stale():
            raise RuntimeError('stale')

        with self.assertRaisesRegex(RuntimeError, 'stale'):
            await self.uploader.upload(ENDPOINT, b'x', 'a', current=stale)
        self.assertFalse(self.uploader.directory.exists())


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cursor = object()
        self.events = []
        self.token = SimpleNamespace(account_key=ACCOUNT.key)

        @contextmanager
        def transaction():
            yield self.cursor

        async def calls(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        class Outbox:
            max_wait_seconds = 60

            def enqueue_media(inner, token, **kw):
                self.events.append(('enqueue', token, kw))
                return SimpleNamespace(delivery_ids=(42,), created=True)

        class Sender:
            async def send_delivery(inner, delivery_id):
                self.events.append(('send', delivery_id))
                return SendOutcome('committed', '', delivery_id)

        self.runtime = SimpleNamespace(_calls=calls, deliveries=SimpleNamespace(transaction=transaction),
            store=SimpleNamespace(admitted=lambda c, e, a: True, clock=lambda: 100),
            _stopping=False, _token=self.token, outbox=Outbox(), sender=Sender())
        self.service = FileServices(self.runtime, self.token,
            SimpleNamespace(state_dir=self.tmp.name, sandbox_manager=object()))
        self.args = dict(endpoint=ENDPOINT, requester=ACTOR, content=b'abc', filename='a.txt',
                         logical_key='TEST_key', source_scope_key='TEST_scope', expires_at=500,
                         source_native_message_id='TEST_message', source_canonical_message_id=3,
                         source_generation=7, turn_id=9)
        self.account = patch.object(self.service, '_account', side_effect=lambda cursor: self.events.append(('fence', cursor)))
        self.permitted = patch('src.plugins.ai_chat.adapters.discord.files.permitted', return_value=True)
        self.account.start()
        self.permitted.start()
        self.addCleanup(self.account.stop)
        self.addCleanup(self.permitted.stop)

    async def test_send_uses_shared_runtime_and_enqueue_transaction(self):
        self.assertIsInstance(self.service.generation, FileRuntime)
        self.assertIs(self.service.config.manager.__class__, object)
        async def current():
            self.events.append(('current',))
        outcome = await self.service.send_bytes(**self.args, current=current, job_request={'request_id': 'TEST'},
            check_transaction=lambda cursor: self.events.append(('transaction', cursor)))
        self.assertEqual(outcome, SendOutcome('committed', '', 42))
        enqueue = next(e for e in self.events if e[0] == 'enqueue')
        kw = enqueue[2]
        self.assertIs(enqueue[1], self.token)
        self.assertEqual(kw['expires_at'], 500)
        self.assertEqual(kw['source_generation'], 7)
        self.assertEqual(kw['job_request'], {'request_id': 'TEST'})
        self.assertIs(kw['transaction_cursor'], self.cursor)
        self.assertEqual(self.service.uploader.read_uploaded(ENDPOINT, kw['uploaded'].descriptor()).data, b'abc')
        self.assertIn(('transaction', self.cursor), self.events)
        self.assertEqual(self.events[-1], ('send', 42))

    async def test_defer_does_not_enqueue_or_send_early(self):
        callback = await self.service.send_bytes(**self.args, defer=True)
        self.assertFalse(any(e[0] in {'enqueue', 'send'} for e in self.events))
        self.assertEqual(callback(self.cursor), 42)
        self.assertFalse(any(e[0] == 'send' for e in self.events))

    async def test_admission_and_conversation_denial_prevent_upload(self):
        self.runtime.store.admitted = lambda *args: False
        self.service.admission = self.runtime.store.admitted
        with self.assertRaisesRegex(FileUploadError, 'not_admitted'):
            await self.service.send_bytes(**self.args)
        self.service.admission = lambda *args: True
        self.permitted.stop()
        with patch('src.plugins.ai_chat.adapters.discord.files.permitted', return_value=False):
            with self.assertRaisesRegex(FileUploadError, 'conversation_stopped'):
                await self.service.send_bytes(**self.args)
        self.assertFalse(self.service.uploader.directory.exists())

    async def test_existing_job_does_not_resend(self):
        self.runtime.outbox.enqueue_media = lambda *a, **k: SimpleNamespace(delivery_ids=(42,), created=False)
        self.runtime.outbox.get = lambda *a: {'status': 'pending', 'wait_reason': 'TEST_wait'}
        outcome = await self.service.send_bytes(**self.args, job_request={'request_id': 'TEST'})
        self.assertEqual(outcome, SendOutcome('pending', 'TEST_wait', 42))
        self.assertFalse(any(e[0] == 'send' for e in self.events))
