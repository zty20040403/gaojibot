"""Candidate host-only scoped media lookup; references are not capabilities.

The caller supplies its actual executing Actor/Endpoint. No event, raw URL,
numeric QQ identity, cross-route history alias or user-selected target enters
this API. Each read rechecks the host source, then the physical ledger origin.
"""
from ...application.media_refs import LedgerMediaResolver as SharedLedgerMediaResolver

from src.plugins.ai_chat.message_ir import MediaNode
from src.plugins.ai_chat.platform_types import EndpointKey


from ...media.types import ExternalText, MediaDenied, bounded_text




class LedgerMediaResolver(SharedLedgerMediaResolver):
    def __init__(self, *, endpoint, **kwargs):
        if not isinstance(endpoint, EndpointKey) or endpoint.account.platform != 'qq-official':
            raise MediaDenied('invalid_media_context')
        super().__init__(endpoint=endpoint, **kwargs)


async def transcribe(source, *, resolver, fetcher, local_asr=None):
    await resolver.require(source)
    node = source.node
    if not isinstance(node, MediaNode) or node.media_kind != 'audio':
        raise MediaDenied('voice_reference_required')
    text = node.raw_data.get('asr_refer_text')
    if (node.source_type == 'qq-official.attachment'
            and node.raw_data.get('asr_source') == 'platform_external_content'
            and isinstance(text, str) and text.strip()):
        bounded, truncated = bounded_text(text)
        return ExternalText('tencent_asr', bounded, truncated)
    if local_asr is None:
        return ExternalText('unrecognized', '')
    # Never infer a codec from a .wav URL suffix or trust declared MIME.
    content = await fetcher.fetch(source, resolver=resolver, audio=True)
    await resolver.require(source)
    result = await local_asr.transcribe(content.content, current=lambda: resolver.require(source))
    await resolver.require(source)
    bounded, truncated = bounded_text(result)
    return ExternalText('configured_local_asr', bounded, truncated)
