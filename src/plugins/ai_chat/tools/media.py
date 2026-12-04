"""Neutral tools over a host-created MediaSession, never an Event or Bot."""
import asyncio
import json
import logging
import re

from src.plugins.ai_chat.tools.registry import FunctionTool, ToolRegistry
from src.plugins.ai_chat.tools.stickers import fresh_first, recent_sends
from src.plugins.ai_chat.tool_images import ToolImage
from ..media.types import ExternalText, MediaDenied

def _session(context):
    return getattr(context.platform,'media_session',None)


_logger = logging.getLogger(__name__)

_UNSENDABLE = frozenset({'sticker_content_unavailable', 'sticker_bytes_unavailable'})


async def _send_sticker(session, turn, arguments):
    if turn.sticker_sent:
        return {'state':'skipped','message':'这次回复已经发过一张表情包了。'}
    handle = arguments.get('media_handle')
    if handle:
        # An exact handle must come from this turn's find_stickers; the session checks that.
        return await _deliver_sticker(session, turn, [handle], chosen=False)
    # No query is "just send one": the library then offers the least-sent stickers first.
    query = str(arguments.get('query') or '').strip()
    library = turn.context.app.media_library
    if library is None:
        return {'state':'unavailable','message':'表情包库没有启用，这次发不了表情包。'}
    records = fresh_first(await library.search_stickers(query, limit=20), await recent_sends(turn))
    used = turn.sticker_handles_this_turn
    candidates = [item.handle for item in records
                  if item.mime_type in session.sendable_stickers and item.handle not in used][:3]
    if not candidates:
        return {'state':'not_found','message':'表情包库里没有合适的，换个说法或者不发。'}
    return await _deliver_sticker(session, turn, candidates, chosen=True)


async def _deliver_sticker(session, turn, candidates, *, chosen):
    # A chosen sticker whose file turns out unusable (too large, changed on disk) yields to the next.
    for handle in candidates:
        if chosen:
            turn.sticker_handles_this_turn.add(handle)
        observed = frozenset(turn.sticker_handles_this_turn | turn.sticker_handles_seen)
        try:
            result = await session.sticker({'media_handle':handle},observed)
        except MediaDenied as exc:
            if handle in observed:
                # A broken file is not offered again this turn.
                turn.sticker_handles_this_turn.add(handle)
            if not chosen or str(exc) not in _UNSENDABLE or handle == candidates[-1]:
                raise
            continue
        turn.sticker_handles_this_turn.add(handle)
        turn.sticker_sent = True
        if (isinstance(result, dict) and result.get('artifact_id') and result.get('state') in {
                'queued', 'stored', 'uploading', 'uploaded', 'publishing', 'published', 'handed_off', 'message_accepted', 'committed'}):
            turn.delivered = True
        await _record_sent(turn, handle)
        return result


# The model asks for an unrequested sticker by ending its reply with [表情：…]
# instead of a tool call, which would cost a whole extra model round.
STICKER_MARKER = re.compile(r"\[表情[:：]\s*([^\]\n]{1,80})\]")


def strip_sticker_markers(text):
    """Text without markers, and the last marker's query (or None)."""
    found = STICKER_MARKER.findall(text or "")
    cleaned = STICKER_MARKER.sub("", text or "").rstrip()
    return cleaned, (found[-1].strip() or None) if found else None


async def take_sticker_marker(session, turn, answer):
    """Remove markers; queue one matching sticker after the reply."""
    cleaned, query = strip_sticker_markers(answer)
    if query is None or turn.sticker_sent or not session.enabled('send_sticker'):
        return cleaned
    try:
        await _send_sticker(session, turn, {'query': query})
    except MediaDenied as error:
        _logger.warning('Proactive sticker not sent: %s', error)
    return cleaned


async def _record_sent(turn, handle):
    """Least-sent stickers come first only if sends are counted."""
    library = turn.context.app.media_library
    if library is None:
        return
    try:
        await asyncio.to_thread(library.mark_sent, int(handle.removeprefix('media#')))
    except Exception:
        _logger.exception('Recording sticker %s as sent failed', handle)


def media_registry(registry, context, *, names, definition):
    if _session(context) is None:
        return registry
    def handler(name):
        def available(ctx):
            session=_session(ctx)
            return session is not None and session.enabled(name)
        async def execute(turn, arguments):
            session=_session(turn.context)
            if session is None or not session.enabled(name):
                return json.dumps({'ok':False,'code':'media_unavailable'})
            try:
                if name=='view_image':result=await session.view_image(arguments)
                elif name=='reply_with_voice':
                    result=await session.reply_with_voice(arguments)
                    if (isinstance(result,dict) and result.get('artifact_id')
                            and result.get('state') in {'pending','committed'}):
                        turn.delivered = True
                elif name=='import_file_to_sandbox':result=await session.import_file(arguments)
                elif name=='transcribe_voice':result=await session.voice(arguments)
                elif name=='read_attachment':result=await session.document(arguments)
                elif name in {'view_forward','send_forward_summary'}:
                    result=await session.forward(arguments,send=name=='send_forward_summary')
                    if (name=='send_forward_summary' and isinstance(result,dict) and result.get('artifact_id')
                            and result.get('state') in {'stored','uploading','uploaded','publishing','published',
                                                       'handed_off','message_accepted'}):
                        turn.delivered = True
                else:result=await _send_sticker(session,turn,arguments)
                if isinstance(result, ToolImage):
                    return result
                if isinstance(result,ExternalText):
                    result={'text':result.text,'source':result.source,'trust':result.trust,'truncated':result.truncated}
                return json.dumps({'ok':True,**result},ensure_ascii=False)
            except MediaDenied as error:
                message = {
                    'media_download_url_missing':'附件未提供下载地址，无法读取内容（PDF 也需要实际文件字节）。可尝试重新上传为可下载附件；若平台仍不给地址，仍无法读取。',
                    'download_http_rejected':f'媒体下载被服务器拒绝（HTTP {error.http_status}）；不能确定是否过期。可尝试重新发送可下载附件。',
                    'media_reference_unavailable':'该引用不可用于读取媒体；请选择本会话可见的入站附件。不会改读出站消息或回退到其他引用。',
                    'document_reader_unavailable':'直接读取仅支持 UTF-8 文本/Markdown/JSON；PDF/表格/压缩包请先用 import_file_to_sandbox 下载到 VM 处理。',
                }.get(str(error), '此媒体读取或投递未完成。')
                details = {'http_status': error.http_status} if error.http_status is not None else {}
                return json.dumps({'ok':False,'code':str(error),'message':message,**details},ensure_ascii=False)
        tool = definition(name)
        session = _session(context)
        if name in {'view_image','read_attachment','transcribe_voice'}:
            limit = (session.service.image_fetcher.max_bytes if name == 'view_image' and session.frontend_vision
                     else session.service.config.max_download_bytes)
            tool['function']['description'] += (
                f" 下载上限 {limit} 字节；"
                f"本地转写回退{'已配置' if session.service.asr is not None else '不可用'}。")
        return FunctionTool(tool,available,execute,platform_neutral=True)
    found=set()
    handlers=[]
    for original in registry.handlers:
        name=original.definition['function']['name']
        handlers.append(handler(name) if name in names else original)
        found.add(name)
    handlers.extend(handler(name) for name in sorted(names-found))
    return ToolRegistry(handlers)
