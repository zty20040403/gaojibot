"""QQ progress rendering and limits on the shared progress outbox."""
import logging

from ...message_ir import MessageBody, TextNode
from ...platform_delivery.progress import ProgressEmitter as SharedProgressEmitter
from .renderer import render_plan


class ProgressEmitter(SharedProgressEmitter):
    key_prefix = 'qq-progress:'
    max_chars = 200

    def _render(self, context, text):
        return render_plan(MessageBody((TextNode(0, text),)), context.endpoint, max_chars=200, max_parts=1)

    def _enqueue_failed(self, error):
        logging.getLogger(__name__).warning('QQ progress enqueue failed: %s', type(error).__name__)
