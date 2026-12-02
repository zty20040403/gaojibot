"""Media references and external text values; references are not capabilities."""
from dataclasses import dataclass, field
import re

from ..message_ir import CardNode, ForwardNode, MediaNode, TextNode
from ..platform_types import ActorKey, EndpointKey


class MediaDenied(ValueError):
    """Fixed safe reasons only; no URL, ASR, identifiers or provider exception."""

    def __init__(self, reason, *, http_status=None):
        super().__init__(reason)
        self.http_status = http_status


@dataclass(frozen=True)
class MediaRef:
    canonical_id: int
    segment_index: int

    def __post_init__(self):
        if (type(self.canonical_id) is not int or self.canonical_id < 1
                or type(self.segment_index) is not int or not 0 <= self.segment_index < 512):
            raise MediaDenied('invalid_media_reference')


@dataclass(frozen=True)
class MediaSource:
    ref: MediaRef
    endpoint: EndpointKey = field(repr=False)
    requester: ActorKey = field(repr=False)
    node: MediaNode | CardNode | ForwardNode | TextNode = field(repr=False)
    body_digest: str = field(repr=False)


@dataclass(frozen=True)
class ExternalText:
    source: str
    text: str = field(repr=False)
    truncated: bool = False
    # Explicit data classification; never consume as commands/owner evidence.
    trust: str = 'external_content'


def bounded_text(text, maximum=12000):
    if not isinstance(text, str) or '\x00' in text:
        raise MediaDenied('invalid_external_text')
    try:
        raw = text.encode('utf-8')
    except UnicodeError:
        raise MediaDenied('invalid_external_text') from None
    return raw[:maximum].decode('utf-8', errors='ignore'), len(raw) > maximum


def text_link(node):
    """One literal HTTPS link in this exact message segment, not a tool URL.

    Ambiguous multi-link segments require a more specific source; no model
    chooses a replacement URL or drives redirects. Full pinning happens later.
    """
    if not isinstance(node, TextNode):
        return None
    links = re.findall(r'https://[^\s<>"\']+', node.text)
    return links[0] if len(links) == 1 and len(links[0]) <= 8192 else None
