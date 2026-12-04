"""Account-bound media sessions, bounded readers, OCR and sandbox import."""
from contextlib import nullcontext
import hashlib
from pathlib import Path
import re

from src.plugins.ai_chat.message_ir import CardNode, ForwardNode, MediaNode, TextNode
from src.plugins.ai_chat.model_budget import ModelCallBudget, active_model_budget, model_budget_scope
from ..media.content_reader import PinnedContentReader, read_text_document
from ..media.local_asr import LocalASR, LocalASRConfig
from ..media.types import MediaRef, MediaDenied, text_link
from .media_budget import OCRUsage
from ..media.vision_adapter import VisionAdapter




class MediaService:
    def __init__(self, runtime, token, app, config, *, session_type, verify_sticker, media_prefix):
        self.session_type, self.verify_sticker, self.media_prefix = session_type, verify_sticker, media_prefix
        self.runtime, self.token, self.app, self.config = runtime, token, app, config
        self.closed = False
        self.fetcher = PinnedContentReader(max_bytes=config.max_download_bytes,
                                          timeout=min(config.timeout_seconds, 30))
        self.file_fetcher = PinnedContentReader(max_bytes=100*1024*1024, timeout=120)
        self.image_fetcher = PinnedContentReader(max_bytes=min(app.settings.media_max_vision_bytes, 100*1024*1024),
                                                timeout=min(config.timeout_seconds, 30))
        worker = getattr(app, 'vision_worker', None)
        self.vision = VisionAdapter(worker, timeout=config.timeout_seconds) if config.ocr and worker is not None and getattr(app,'usage_store',None) is not None else None
        self.asr = None
        if config.local_asr:
            settings = app.settings
            model = getattr(settings, 'video_whisper_model_path', '')
            if model and Path(model).is_absolute():
                # Same configured model/threads and executable defaults as
                # DeepVideoAnalyzer; no invented NapCat or package fallback.
                cfg = LocalASRConfig(Path(model),
                    max_bytes=config.max_download_bytes, timeout=config.timeout_seconds,
                    threads=min(getattr(settings,'video_whisper_threads',2),8))
                if cfg.available():
                    self.asr = LocalASR(cfg)

    async def close(self):
        self.closed = True

    async def unsolicited_sticker(self, query, endpoint, actor):
        """Select and verify a curated image without creating a foreground turn."""
        if (self.closed or not self.config.stickers or self.runtime._stopping
                or self.runtime._token is not self.token or self.runtime.services.file_service is None
                or self.app.media_library is None):
            raise MediaDenied('sticker_unavailable')
        def select():
            records = self.app.media_library.find_stickers(query, limit=5)
            for record in records:
                try:
                    return self.verify_sticker(self, record.handle, endpoint, actor)
                except MediaDenied as error:
                    if str(error) not in {'sticker_content_unavailable', 'sticker_bytes_unavailable'}:
                        raise
            raise MediaDenied('sticker_content_unavailable')
        return await self.runtime._calls(select)

    async def foreground(self, inbound, platform):
        if (platform.execution.token is not self.token or platform.inbound != inbound
                or platform.account.key != self.token.account_key):
            raise MediaDenied('media_runtime_source_mismatch')
        session = self.session_type(self, inbound, platform)
        row = await session.current()
        session.deadline = row['deadline_at']
        session.image_available = session.file_available = await self.runtime._calls(session._route_ready)
        return session


class MediaSession:


    def __init__(self, service, inbound, platform):
        self.service, self.inbound, self.platform = service, inbound, platform
        self.pending_text = []
        self.voice_sent = False
        self.selected_sticker = None
        self.frontend_vision = False
        self.images = {}
        self.deadline = None
        self.image_available = self.file_available = False
        self.resolver = self.resolver_type(endpoint=inbound.endpoint, requester=inbound.actor,
            ledger=service.app.message_ledger, db_call=service.runtime._calls,
            current=self.current_actor, scope=inbound.scope)

    def _current(self):
        service, platform = self.service, self.platform
        if (service.closed or service.runtime._stopping or service.runtime._token is not service.token):
            raise MediaDenied('media_runtime_unavailable')
        with service.runtime.deliveries.transaction() as cursor:
            now = int(service.runtime.store.clock())
            row = platform.execution.current(cursor, now)
            self._check_row(row, int(service.runtime.store.clock()))
            return dict(row)

    def _check_row(self, row, now):
        if (row['state'] != 'executing' or row['deadline_at'] <= now
                or self.deadline is not None and row['deadline_at'] != self.deadline):
            raise MediaDenied('media_execution_unavailable')

    async def current(self):
        return await self.service.runtime._calls(self._current)

    async def current_actor(self, endpoint, actor):
        if (endpoint, actor) != (self.inbound.endpoint, self.inbound.actor):
            raise MediaDenied('media_runtime_source_mismatch')
        await self.current()
        return True


    def _route_ready(self):
        files = self.service.runtime.services.file_service
        if files is None:
            return False
        with files.transaction() as cursor:
            self.platform.execution.current(cursor, int(files.clock()))
            return files._route(cursor, self.inbound.endpoint, self.inbound.actor, 1) is True

    async def source(self, arguments, kind, *, recent=False):
        row = await self.current()
        handle = arguments.get('message_handle')
        ids = (row['canonical_message_id'],)
        if handle is not None:
            if not isinstance(handle, str) or not re.fullmatch(r'msg#[1-9][0-9]{0,18}', handle):
                raise MediaDenied('invalid_media_reference')
            ids, recent = (int(handle[4:]),), False
        elif recent:
            ids = getattr(self.inbound, 'batch_message_ids', ()) or ids
        ledger, calls = self.service.app.message_ledger, self.service.runtime._calls
        def accepts(node):
            return (isinstance(node, MediaNode) and node.media_kind in kind or
                    isinstance(node, ForwardNode) and 'forward' in kind or
                    isinstance(node, CardNode) and 'card' in kind or
                    isinstance(node, TextNode) and 'link' in kind and text_link(node) is not None)
        async def candidates():
            for canonical in ids:
                yield canonical, await calls(ledger.get_in_scope, self.inbound.scope, canonical)
            if recent:
                for filters in ({'actor_key': self.inbound.actor.key, 'limit': 10}, {'limit': 100}):
                    messages = await calls(ledger.history, self.inbound.scope,
                        before_id=max(ids) + 1, newest=True, **filters)
                    for message in reversed(messages):
                        yield message.canonical_message_id, message
        async for canonical, message in candidates():
            if message is None or recent and (message.direction != 'inbound'
                    or message.source_endpoint_key != self.inbound.endpoint.key):
                continue
            indexes = [node.segment_index for node in message.body.nodes if accepts(node)]
            if not indexes:
                continue
            index = arguments.get('segment_index')
            source = await self.resolver.resolve(MediaRef(canonical, indexes[0] if index is None else index))
            if not accepts(source.node):
                raise MediaDenied('media_reference_unavailable')
            return source
        raise MediaDenied('image_not_found_use_message_handle_msg#' if recent else 'media_reference_unavailable')

    async def image_source(self, arguments):
        return await self.source(arguments, {'image', 'sticker'}, recent=True)

    async def view_image(self, arguments):
        if self.frontend_vision:
            from .image_input import read_image
            return await read_image(self, await self.image_source(arguments))
        return await self.ocr(arguments)

    async def input_images(self):
        from .image_input import current_images
        return await current_images(self)

    async def ocr(self, arguments):
        source = await self.image_source(arguments)
        parent = active_model_budget()
        if parent is not None and (not callable(parent.before_request)
                                  or not callable(parent.reserve_request)):
            raise MediaDenied('guarded_model_budget_required')
        usage = OCRUsage(self, source)
        row = await self.current()
        from ..model_billing import scoped
        billing = scoped(self.service.app,self.inbound.endpoint,'ocr',self.inbound.actor,
            turn_id=row['journal_turn_id'],current=usage.current)
        scope = (nullcontext() if parent is not None else model_budget_scope(ModelCallBudget(
            self.service.config.model_max_tokens, max_requests=1,
            before_request=usage.current, reserve_request=usage.reserve)))
        try:
            with scope,billing:
                return await self.service.vision.recognize(source, resolver=self.resolver, fetcher=self.service.fetcher)
        finally:
            await usage.settle()



    async def document(self, arguments):
        source = await self.source(arguments, {'file','card','link'})
        data = await self.service.fetcher.fetch(source, resolver=self.resolver)
        result = read_text_document(data)
        await self.resolver.require(source)
        return result

    async def import_file(self, arguments):
        from ..background_tools import workspace_owner
        import mimetypes
        source = await self.source(arguments, {'file', 'video', 'audio', 'image', 'sticker'})
        download = await self.service.file_fetcher.fetch(source, resolver=self.resolver)
        name = Path(source.node.name).name
        name = re.sub(r'[^\w.()\-]', '_', name)[:120]
        if not name or name in {'.', '..'}:
            name = 'attachment' + (mimetypes.guess_extension(download.declared_mime) or '.bin')
        path = f'/work/chat/{source.ref.canonical_id}-{source.ref.segment_index}-{name}'
        manager, owner = self.service.app.sandbox_manager, workspace_owner(self.inbound.endpoint)
        sandbox = await manager.ensure_default(owner)
        await self.resolver.require(source)
        await manager.write_file(owner, sandbox['sandbox_id'], path, download.content, allow_large=True)
        return {'path': path, 'bytes': len(download.content), 'mime': download.declared_mime,
                'media_handle': f'{source.node.media_kind}#{source.ref.canonical_id}.{source.ref.segment_index}',
                'message': '文件已放入当前会话的 VM，请把路径和 media_handle 一起交给后台 agent 处理。'}


    def _turn_file_meta(self):
        self._current()
        runtime, platform = self.service.runtime, self.platform
        if runtime.services.file_service is None:
            raise MediaDenied('file_runtime_unavailable')
        with runtime.deliveries.transaction() as cursor:
            now = int(runtime.store.clock())
            row = platform.execution.current(cursor, now)
            if row['state'] != 'executing' or row['execution_kind'] != 'chat' or now >= row['deadline_at']:
                raise MediaDenied('artifact_source_unavailable')
            from ..platform_delivery.conversation_control import state
            return (platform.execution.handle.execution_id, row['deadline_at'],
                    row['journal_turn_id'], state(cursor, self.inbound.endpoint)['stop_generation'])

    async def _send_bytes(self, content, filename, logical, *, defer=False):
        execution_id, deadline_at, turn_id, generation = await self.service.runtime._calls(self._turn_file_meta)
        handle = self.platform.execution.handle
        key = self.service.media_prefix + execution_id + ':' + hashlib.sha256(logical.encode()).hexdigest()
        return await self.service.runtime.services.file_service.send_bytes(
            endpoint=self.inbound.endpoint,
            requester=self.inbound.actor,
            content=content,
            filename=filename,
            logical_key=key,
            source_scope_key=handle.scope_key,
            expires_at=deadline_at,
            source_native_message_id=self.inbound.native_message_id,
            source_canonical_message_id=handle.canonical_message_id,
            turn_id=turn_id,
            source_generation=generation,
            current=self.current,
            defer=defer,
        )

    async def sticker(self, arguments, observed_handles):
        handle = arguments.get('media_handle')
        if (not isinstance(handle,str) or re.fullmatch(r'media#[1-9][0-9]{0,18}',handle) is None
                or handle not in observed_handles):
            raise MediaDenied('sticker_reference_unavailable')
        await self.current()
        await self.service.runtime._calls(self._turn_file_meta)
        content,filename,sticker = await self.service.runtime._calls(
            self.service.verify_sticker, self.service, handle, self.inbound.endpoint, self.inbound.actor)
        await self.current()
        # Uploaded now; queued in the turn's finish right after the reply text,
        # so the sticker always follows the words (turns.ExecutionLifecycle.finish).
        enqueue = await self._send_bytes(content, filename, 'sticker:' + handle, defer=True)
        self.platform.pending_media.append(enqueue)
        self.selected_sticker = handle
        return {'state': 'queued', 'artifact_id': f'pending:{handle}',
                'media_handle':handle,'summary':sticker.summary,'emotion':list(sticker.emotions),
                'message':'表情包已选好，会跟在这条回复后面发出。被问起时按 summary 描述这张图。'}

    async def take_sticker_marker(self, turn, answer):
        from ..tools.media import take_sticker_marker
        return await take_sticker_marker(self, turn, answer)

    def finish(self, answer):
        # These are bounded original texts; final M3 rendering escapes all native
        # markup. No tool directly sends an extra message or spends a window.
        return '\n\n'.join([answer,*self.pending_text])
