"""Attachment cache tests use only in-memory jobs and local temporary files."""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from src.plugins.ai_chat.application.attachment_cache import AttachmentCache
from src.plugins.ai_chat.media.content_reader import DownloadedContent
from src.plugins.ai_chat.media.types import MediaDenied, MediaRef, MediaSource
from src.plugins.ai_chat.message_ir import MediaNode, MessageBody, body_to_json
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from src.plugins.ai_chat.workers.durable_jobs import DurableJobWorker

ENDPOINT = EndpointKey(AccountKey('discord', 'TEST_APP', 'test'), 'group', 'TEST_CHANNEL')
URL = 'https://media.example.invalid/TEST_FILE?signature=TEST_SIGNATURE'


class Jobs:
    lease_seconds = 300

    def __init__(self):
        self.rows, self.cursors = {}, []

    def enqueue(self, **kwargs):
        self.cursors.append(kwargs['transaction_cursor'])
        key = kwargs['idempotency_key']
        created = key not in self.rows
        if created:
            self.rows[key] = SimpleNamespace(**{name: kwargs[name] for name in
                ('kind', 'idempotency_key', 'scope_key', 'payload', 'max_attempts')},
                job_id=len(self.rows) + 1, handle=f'job#{len(self.rows) + 1}', status='pending', attempts=0,
                lease_owner='', lease_generation=0, lease_until=0, result={})
        return self.rows[key], created

    @contextmanager
    def _transaction(self):
        yield self

    def execute(self, sql, args):
        self.selected = [job for job in self.rows.values() if
            (job.kind, job.scope_key, str(job.payload['canonical_id'])) == args[:3]
            and (len(args) == 3 or job.idempotency_key == args[3])]
        return self

    def fetchall(self):
        return self.selected

    def _row(self, row):
        return row

    def get(self, job_id):
        return next(job for job in self.rows.values() if job.job_id == job_id)

    def mark_succeeded(self, job_id, owner, *, result, **kwargs):
        job = self.get(job_id)
        job.status, job.result = 'succeeded', result
        return True

    def mark_failed(self, job_id, owner, error, **kwargs):
        job = self.get(job_id)
        job.status, job.last_error = 'failed', error
        return True


class CacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.jobs, self.cursor = Jobs(), object()
        self.reader = SimpleNamespace(fetch=AsyncMock(side_effect=self.download))
        self.cache = AttachmentCache(self.jobs, self.directory.name, self.calls, self.reader)
        self.node = MediaNode(0, 'file', source=URL, name='TEST_FILE')
        self.body = MessageBody((self.node,))
        actor = ActorKey(ENDPOINT.account, 'user', '', 'TEST_USER')
        self.source = MediaSource(MediaRef(1, 0), ENDPOINT, actor, self.node, 'TEST_DIGEST')

    async def calls(self, function, *args, **kwargs):
        return function(*args, **kwargs)

    async def download(self, source, *, resolver):
        await resolver.require(source)
        self.assertEqual(source.node.source, URL)
        return DownloadedContent(b'TEST_BYTES', 'application/octet-stream')

    def enqueue(self, endpoint=ENDPOINT, canonical=1, body=None):
        return self.cache.enqueue(self.cursor, endpoint, canonical, body or self.body, 1)

    async def run_job(self, job):
        job.status, job.attempts = 'running', 1
        job.lease_owner, job.lease_generation = 'TEST_WORKER', 1
        job.lease_until = time.time() + 300
        worker = DurableJobWorker(self.jobs, logger=logging.getLogger('TEST_CACHE'),
                                  database_calls=self.calls, worker_id='TEST_WORKER')
        worker.register(job.kind, self.cache.execute)
        await worker._execute(job)

    async def test_atomic_enqueue_dedup_all_media_and_immutable_body(self):
        body = MessageBody(tuple(replace(self.node, segment_index=i, media_kind=kind)
            for i, kind in enumerate(('image', 'sticker', 'file', 'video', 'audio'))))
        original = body_to_json(body)
        first, second = self.enqueue(body=body), self.enqueue(body=body)
        self.assertEqual(len(first), 5)
        self.assertTrue(all(created for _, created in first))
        self.assertFalse(any(created for _, created in second))
        self.assertTrue(all(cursor is self.cursor for cursor in self.jobs.cursors))
        self.assertTrue(all(job.max_attempts == 1 for job, _ in first))
        self.assertEqual(body_to_json(body), original)
        self.assertEqual(set(first[0][0].payload), {'endpoint', 'canonical_id', 'segment_index', 'source'})

    async def test_restart_reads_local_copy_without_cdn_and_fetch_rechecks_authority(self):
        job, _ = self.enqueue()[0]
        await self.run_job(job)
        cache = AttachmentCache(self.jobs, self.directory.name, self.calls, self.reader)
        self.reader.fetch.side_effect = AssertionError('CDN expired')
        resolver = SimpleNamespace(require=AsyncMock())
        result = await cache.fetch(self.source, resolver=resolver)
        self.assertEqual(result.content, b'TEST_BYTES')
        self.assertEqual(await cache.read(self.source), b'TEST_BYTES')
        self.assertEqual(resolver.require.await_count, 2)
        await cache.wait_for_message(ENDPOINT, 1)
        self.assertEqual(self.reader.fetch.await_count, 1)
        self.assertNotIn('TEST_SIGNATURE', str(job.result))

    async def test_account_environment_endpoint_and_segment_isolation(self):
        endpoints = [ENDPOINT, replace(ENDPOINT, native_conversation_id='TEST_OTHER'),
            replace(ENDPOINT, account=replace(ENDPOINT.account, app_id='TEST_OTHER')),
            replace(ENDPOINT, account=replace(ENDPOINT.account, environment='sandbox'))]
        for endpoint in endpoints:
            await self.run_job(self.enqueue(endpoint)[0][0])
        digest = hashlib.sha256(b'TEST_BYTES').hexdigest()
        self.assertEqual(len({self.cache._path(endpoint, digest) for endpoint in endpoints}), 4)
        for source in (replace(self.source, ref=MediaRef(1, 1)),
                       replace(self.source, ref=MediaRef(2, 0)),
                       replace(self.source, node=replace(self.node, source=URL + 'changed'))):
            with self.assertRaises(MediaDenied):
                await self.cache.read(source)
        other = replace(ENDPOINT, native_conversation_id='TEST_MISSING')
        with self.assertRaisesRegex(MediaDenied, 'missing'):
            await self.cache.read(replace(self.source, endpoint=other))

    async def test_cancelled_job_and_revoked_resolver_never_return_bytes(self):
        job, _ = self.enqueue()[0]
        job.status = 'cancelled'
        with self.assertRaisesRegex(MediaDenied, 'cancelled'):
            await self.cache.read(self.source)
        resolver = SimpleNamespace(require=AsyncMock(side_effect=MediaDenied('revoked')))
        with self.assertRaisesRegex(MediaDenied, 'revoked'):
            await self.cache.fetch(self.source, resolver=resolver)
        self.reader.fetch.assert_not_awaited()
        job.status, job.lease_until = 'running', 0
        with self.assertRaisesRegex(MediaDenied, 'lease_unavailable'):
            await self.cache.execute(job)
        self.assertFalse(list(Path(self.directory.name).rglob('*')))

    async def test_failure_pending_wait_and_corruption_are_explicit_without_retries(self):
        job, _ = self.enqueue()[0]
        with self.assertRaisesRegex(MediaDenied, 'pending'):
            await self.cache.wait_for_message(ENDPOINT, 1, timeout=0.01)
        self.reader.fetch.side_effect = MediaDenied('download_unavailable')
        with self.assertLogs('TEST_CACHE', level='WARNING'):
            await self.run_job(job)
        self.assertEqual(job.status, 'failed')
        self.assertEqual(job.last_error, 'download_unavailable')
        with self.assertRaisesRegex(MediaDenied, 'failed'):
            await self.cache.read(self.source)
        with self.assertRaisesRegex(MediaDenied, 'failed'):
            await self.cache.wait_for_message(ENDPOINT, 1)
        self.assertFalse(self.enqueue()[0][1])
        self.assertEqual(self.reader.fetch.await_count, 1)
        job.status, job.result = 'succeeded', {'sha256': 'a' * 64, 'bytes': 1, 'mime': ''}
        path = self.cache._path(ENDPOINT, 'a' * 64)
        path.parent.mkdir(parents=True)
        path.write_bytes(b'x')
        with self.assertRaisesRegex(MediaDenied, 'changed'):
            await self.cache.read(self.source)
        path.unlink()
        with self.assertRaisesRegex(MediaDenied, 'unavailable'):
            await self.cache.read(self.source)
        self.assertFalse(list(Path(self.directory.name).rglob('*.tmp')))
