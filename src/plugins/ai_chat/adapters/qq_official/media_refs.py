"""Candidate host-only scoped media lookup; references are not capabilities.

The caller supplies its actual executing Actor/Endpoint. No event, raw URL,
numeric QQ identity, cross-route history alias or user-selected target enters
this API. Each read rechecks the host source, then the physical ledger origin.
"""
import hashlib

from src.plugins.ai_chat.message_ir import CardNode, ForwardNode, MediaNode, TextNode, body_from_json, body_to_json
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey


from ...media.types import ExternalText, MediaDenied, MediaRef, MediaSource, bounded_text


class LedgerMediaResolver:
    def __init__(self, *, endpoint, requester, ledger, db_call, current, scope=None):
        if (not isinstance(endpoint, EndpointKey) or endpoint.account.platform != 'qq-official'
                or not isinstance(requester, ActorKey) or not requester.matches_endpoint(endpoint)
                or not callable(current) or not callable(db_call)):
            raise MediaDenied('invalid_media_context')
        self.endpoint, self.requester = endpoint, requester
        self.scope = scope or endpoint.scope
        self.ledger, self.db_call, self.current = ledger, db_call, current

    async def resolve(self, ref):
        if not isinstance(ref, MediaRef):
            raise MediaDenied('invalid_media_reference')
        if await self.current(self.endpoint, self.requester) is not True:
            raise MediaDenied('media_source_unavailable')
        row = await self.db_call(self.ledger.get_in_scope, self.scope, ref.canonical_id)
        if (row is None or row.canonical_message_id != ref.canonical_id
                or row.scope_key != self.scope.key
                or row.source_endpoint_key != self.endpoint.key
                or row.message_kind != 'chat' or row.direction != 'inbound'):
            raise MediaDenied('media_reference_unavailable')
        # Freeze nested DTOs; the digest is integrity evidence, never permission.
        raw = body_to_json(row.body)
        matches = [n for n in body_from_json(raw).nodes if n.segment_index == ref.segment_index]
        if len(matches) != 1 or not isinstance(matches[0], (MediaNode, CardNode, ForwardNode, TextNode)):
            raise MediaDenied('media_reference_unavailable')
        return MediaSource(ref, self.endpoint, self.requester, matches[0], hashlib.sha256(raw.encode()).hexdigest())

    async def require(self, source):
        if (not isinstance(source, MediaSource) or source.endpoint != self.endpoint
                or source.requester != self.requester):
            raise MediaDenied('media_source_unavailable')
        latest = await self.resolve(source.ref)
        if latest.body_digest != source.body_digest or latest.node != source.node:
            raise MediaDenied('media_reference_changed')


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
