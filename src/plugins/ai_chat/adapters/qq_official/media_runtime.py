"""QQ media configuration, native voice/forward policy and verified uploads."""
from ...application.media_runtime import MediaService as SharedMediaService, MediaSession as SharedMediaSession

from dataclasses import dataclass

import hashlib

import logging

import os

from pathlib import Path

import re

import stat




from .forward_render import forward_text, render_forward

from ...media.image_formats import detect_image, ImageFormatError

from .image_formats import IMAGE_MIMES, MAX_IMAGE_BYTES


from ...media.types import MediaDenied

from .media_refs import LedgerMediaResolver, transcribe




@dataclass(frozen=True)
class MediaConfig:
    ocr: bool = False
    asr: bool = False
    local_asr: bool = False
    documents: bool = False
    forwards: bool = False
    stickers: bool = False
    emoji: bool = False  # Accepted for old host documents; QQ faces cannot be sent.
    max_download_bytes: int = 2 * 1024 * 1024
    timeout_seconds: int = 45
    model_max_tokens: int = 65536

    def __post_init__(self):
        if (any(type(getattr(self, name)) is not bool for name in (
                'ocr','asr','local_asr','documents','forwards','stickers','emoji'))
                or any(type(value) is not int or not low <= value <= high for value, low, high in (
                    (self.max_download_bytes,1,2*1024*1024), (self.timeout_seconds,1,60),
                    (self.model_max_tokens,1,1000000))) or self.local_asr and not self.asr):
            raise ValueError('invalid_official_media_configuration')


class OfficialMediaService(SharedMediaService):
    def __init__(self, runtime, token, app, config):
        if not isinstance(config, MediaConfig) or token is not runtime._token:
            raise MediaDenied('media_runtime_unavailable')
        super().__init__(runtime, token, app, config, session_type=MediaSession,
            verify_sticker=_verified_sticker, media_prefix='official-media:turn:')


class MediaSession(SharedMediaSession):
    sendable_stickers = IMAGE_MIMES
    resolver_type = LedgerMediaResolver

    def register_tools(self, registry, context):
        from .media_tools import NAMES, definition
        from ...tools.media import media_registry
        return media_registry(registry, context, names=NAMES, definition=definition)


    def enabled(self, name):
        cfg = self.service.config
        return bool({
            'view_image': cfg.ocr and (self.frontend_vision or self.service.vision is not None),
            'transcribe_voice': cfg.asr,
            'read_attachment': cfg.documents,
            'view_forward': cfg.forwards,
            'send_forward_summary': cfg.forwards,
            'send_sticker': cfg.stickers and self.service.runtime.services.file_service is not None
                            and getattr(self.service.app,'media_library',None) is not None and self.image_available,
            'reply_with_voice': self.service.runtime.services.file_service is not None and self.file_available,
            'import_file_to_sandbox': getattr(self.service.app, 'sandbox_manager', None) is not None,
        }.get(name, False))


    async def voice(self, arguments):
        source = await self.source(arguments, {'audio'})
        return await transcribe(source, resolver=self.resolver, fetcher=self.service.fetcher, local_asr=self.service.asr)


    async def reply_with_voice(self, arguments):
        if self.voice_sent:
            return {'state': 'skipped', 'message': '这次回复已经生成一条语音。'}
        from ...voice_reply import synthesize
        await self.current()
        content = await synthesize(arguments['text'])
        self.voice_sent = True
        outcome = await self._send_bytes(content, 'reply.silk', 'voice-reply')
        return {'state': outcome.status, 'message_accepted': outcome.status == 'committed',
                'artifact_id': f'delivery:{outcome.delivery_id}'}


    async def forward(self, arguments, *, send=False):
        source = await self.source(arguments, {'forward'})
        if not send:
            text, truncated = forward_text(source.node)
            return {'text':text,'truncated':truncated,'trust':'external_content'}
        await self.resolver.require(source)
        files = self.service.runtime.services.file_service
        result = render_forward(source.node, self.inbound.endpoint, file_available=files is not None and self.file_available)
        if result.content is not None:
            outcome = await self._send_bytes(result.content, result.filename,
                'forward:' + str(source.ref.canonical_id) + ':' + str(source.ref.segment_index))
            return {'state': outcome.status, 'artifact_id': f'delivery:{outcome.delivery_id}',
                    'message': '转发文件已发送。'}
        self.pending_text.append(result.plan.parts[0].canonical_text)
        return {'state':'prepared_content','message':'有限转发摘要将在本轮最终回复发送。'}


def _verified_sticker(service, handle, endpoint, actor):
    library = service.app.media_library
    connection = library.database.store_connection()
    try:
        row = connection.execute('''SELECT b.sha256,b.byte_size,b.mime_type FROM media_blobs b
            JOIN media_analysis a USING(media_id) JOIN sticker_library s USING(media_id)
            WHERE media_id=? AND a.is_sticker=1 AND s.enabled=1 AND s.banned=0''',
            (int(handle[6:]),)).fetchone()
    finally:
        connection.close()
    if (row is None or row['mime_type'] not in IMAGE_MIMES
            or not 1<=row['byte_size']<=MAX_IMAGE_BYTES):
        raise MediaDenied('sticker_content_unavailable')
    files = service.runtime.services.file_service
    with files.transaction() as cursor:
        files._account(cursor)
        if files._route(cursor, endpoint, actor, row['byte_size']) is not True:
            raise MediaDenied('native_image_route_unavailable')
    record = library.get_sticker(int(handle[6:]))
    if record is None or record.handle != handle or record.mime_type != row['mime_type']:
        raise MediaDenied('sticker_content_unavailable')
    content = _read_library_bytes(library.root,record.storage_path,row['byte_size'],row['sha256'])
    filename = sticker_filename(record.summary, row['mime_type'])
    try:
        detected = detect_image(content,filename)
    except ImageFormatError as error:
        _logger.warning('Sticker %s is not a sendable image: %s', handle, error)
        raise MediaDenied('sticker_content_unavailable') from None
    if detected!=row['mime_type']:
        raise MediaDenied('sticker_content_unavailable')
    return content,filename,record


_logger = logging.getLogger(__name__)


_EXTENSIONS = {'image/png':'png','image/jpeg':'jpg','image/gif':'gif'}


def sticker_filename(summary, mime):
    """The ledger shows our own sticker by filename, so name it after its tag."""
    words = re.sub(r'[^\w一-鿿]+', '', str(summary or ''))[:24]
    return f"表情-{words}.{_EXTENSIONS[mime]}" if words else f"sticker.{_EXTENSIONS[mime]}"


def _read_library_bytes(root,path,size,digest):
    descriptors=[]
    try:
        relative=Path(path).relative_to(Path(root))
        if not relative.parts or any(part in {'','..','.'} for part in relative.parts):
            raise ValueError
        fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW);descriptors.append(fd)
        for part in relative.parts[:-1]:
            fd=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);descriptors.append(fd)
        fd=os.open(relative.name,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=fd);descriptors.append(fd)
        before=os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size!=size or size>MAX_IMAGE_BYTES:
            raise ValueError
        content=bytearray()
        while chunk:=os.read(fd,min(65536,size+1-len(content))):
            content.extend(chunk)
            if len(content)>size:raise ValueError
        after=os.fstat(fd)
        if (len(content)!=size or (before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=
                (after.st_size,after.st_mtime_ns,after.st_ctime_ns) or hashlib.sha256(content).hexdigest()!=digest):
            raise ValueError
        return bytes(content)
    except (OSError,ValueError):
        raise MediaDenied('sticker_bytes_unavailable') from None
    finally:
        for fd in reversed(descriptors):os.close(fd)
