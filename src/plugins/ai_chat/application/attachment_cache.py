"""Durable, endpoint-isolated attachment bytes; canonical IR is never rewritten."""
import asyncio
import hashlib
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace

from src.storage_admission import require_capacity
from ..conversation_keys import account_job_kind
from ..media.content_reader import DownloadedContent, PinnedContentReader
from ..media.types import MediaDenied, MediaRef
from ..message_ir import MediaNode
from ..platform_types import EndpointKey


def _key(endpoint, canonical_id, segment_index):
    raw = f'{endpoint.key}\0{canonical_id}\0{segment_index}'
    return 'attachment:' + hashlib.sha256(raw.encode()).hexdigest()


class AttachmentCache:
    def __init__(self, jobs, root, calls, reader=None):
        self.jobs, self.root, self.calls = jobs, Path(root).resolve(), calls
        self.reader = reader or PinnedContentReader(max_bytes=100 * 1024 * 1024, timeout=120)

    def enqueue(self, cursor, endpoint, canonical_id, body, now):
        """Call inside the ledger/inbox transaction; returns (job, created) pairs."""
        return tuple(self.jobs.enqueue(
            kind=account_job_kind('attachment', endpoint.account.key),
            idempotency_key=_key(endpoint, canonical_id, node.segment_index),
            scope_key=endpoint.key,
            payload={'endpoint': endpoint.key, 'canonical_id': canonical_id,
                     'segment_index': node.segment_index, 'source': node.source},
            max_attempts=1, now=now, transaction_cursor=cursor,
        ) for node in body.nodes if isinstance(node, MediaNode) and node.source)

    def _find(self, endpoint, canonical_id, segment_index=None):
        clause = '' if segment_index is None else ' AND idempotency_key=?'
        with self.jobs._transaction() as cursor:
            rows = cursor.execute('''SELECT * FROM durable_jobs WHERE kind=? AND scope_key=?
                AND payload_json::jsonb->>'canonical_id'=?''' + clause,
                (account_job_kind('attachment', endpoint.account.key), endpoint.key,
                 str(canonical_id), *(() if segment_index is None else
                 (_key(endpoint, canonical_id, segment_index),)))).fetchall()
        return [self.jobs._row(row) for row in rows]

    async def execute(self, job):
        """Register with DurableJobWorker; it owns fenced success/failure settlement."""
        payload = job.payload
        endpoint = EndpointKey.parse(payload['endpoint'])
        ref = MediaRef(payload['canonical_id'], payload['segment_index'])
        if (job.kind != account_job_kind('attachment', endpoint.account.key)
                or job.scope_key != endpoint.key
                or job.idempotency_key != _key(endpoint, ref.canonical_id, ref.segment_index)):
            raise MediaDenied('attachment_job_mismatch')
        source = SimpleNamespace(node=MediaNode(ref.segment_index, 'file', source=payload['source']))

        async def require(actual):
            current = await self.calls(self.jobs.get, job.job_id)
            if (actual is not source or current is None or current.status != 'running'
                    or current.lease_owner != job.lease_owner
                    or current.lease_generation != job.lease_generation
                    or current.lease_until <= time.time()):
                raise MediaDenied('attachment_lease_unavailable')

        downloaded = await self.reader.fetch(source, resolver=SimpleNamespace(require=require))
        digest = hashlib.sha256(downloaded.content).hexdigest()
        await require(source)
        await self.calls(self._save, endpoint, digest, downloaded.content)
        await require(source)
        return {'sha256': digest, 'bytes': len(downloaded.content),
                'mime': downloaded.declared_mime}

    def _path(self, endpoint, digest):
        if not isinstance(digest, str) or re.fullmatch('[a-f0-9]{64}', digest) is None:
            raise MediaDenied('attachment_blob_invalid')
        scope = hashlib.sha256(endpoint.key.encode()).hexdigest()
        return self.root / scope / digest

    def _save(self, endpoint, digest, content):
        require_capacity(len(content))
        path = self._path(endpoint, digest)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_suffix('.' + os.urandom(8).hex() + '.tmp')
        try:
            with temporary.open('xb') as stream:
                os.chmod(temporary, 0o600)
                stream.write(content)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    async def wait_for_message(self, endpoint, canonical_id, *, timeout=15):
        """Finite preparation wait; failed/cancelled jobs never fall back to CDN."""
        try:
            async with asyncio.timeout(timeout):
                while True:
                    jobs = await self.calls(self._find, endpoint, canonical_id)
                    for job in jobs:
                        if job.status in {'failed', 'cancelled'}:
                            raise MediaDenied('attachment_cache_' + job.status)
                    if all(job.status == 'succeeded' for job in jobs):
                        return
                    await asyncio.sleep(0.05)
        except TimeoutError:
            raise MediaDenied('attachment_cache_pending') from None

    async def _read(self, source):
        """The caller must authorize source with its ledger resolver first."""
        ref, endpoint = source.ref, source.endpoint
        jobs = await self.calls(self._find, endpoint, ref.canonical_id, ref.segment_index)
        if len(jobs) != 1:
            raise MediaDenied('attachment_cache_missing')
        job = jobs[0]
        if (not isinstance(source.node, MediaNode) or source.node.segment_index != ref.segment_index
                or job.payload != {'endpoint': endpoint.key, 'canonical_id': ref.canonical_id,
                                   'segment_index': ref.segment_index, 'source': source.node.source}):
            raise MediaDenied('attachment_source_changed')
        if job.status != 'succeeded':
            reason = job.status if job.status in {'failed', 'cancelled'} else 'pending'
            raise MediaDenied('attachment_cache_' + reason)
        result = job.result
        path = self._path(endpoint, result['sha256'])
        try:
            content = await self.calls(self._load, path, result['bytes'])
        except OSError:
            raise MediaDenied('attachment_blob_unavailable') from None
        if hashlib.sha256(content).hexdigest() != result['sha256']:
            raise MediaDenied('attachment_blob_changed')
        return DownloadedContent(content, result['mime'])

    @staticmethod
    def _load(path, size):
        with path.open('rb') as stream:
            content = stream.read(size + 1)
        if len(content) != size:
            raise MediaDenied('attachment_blob_changed')
        return content

    async def read(self, source):
        """Read bytes by authorized MediaSource, checking original endpoint and URL."""
        return (await self._read(source)).content

    async def fetch(self, source, *, resolver, audio=False):
        """Reader seam for existing image/file fetchers, without a CDN fallback."""
        await resolver.require(source)
        downloaded = await self._read(source)
        await resolver.require(source)
        return downloaded
