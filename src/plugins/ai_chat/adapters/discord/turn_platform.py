"""Bind Discord rendering to the shared execution and progress handoff."""
from dataclasses import dataclass

from ...message_ir import MessageBody, TextNode
from ...platform_delivery.progress import ProgressEmitter as SharedProgress
from ...platform_delivery.turn_platform import TurnPlatform
from ...platform_types import EffectiveCapabilities, PlatformFeatures
from .renderer import render_plan


@dataclass(frozen=True)
class DeliveryPolicy:
    pass


class ProgressEmitter(SharedProgress):
    key_prefix = 'discord-progress:'
    max_chars = 2000

    def _render(self, context, text):
        return render_plan(MessageBody((TextNode(0, text),)), context.endpoint)

    def _enqueue_failed(self, error):
        raise error


class DiscordTurnPlatform(TurnPlatform):
    platform_name = 'discord'
    features = PlatformFeatures(markdown=True)
    delivery_policy = DeliveryPolicy
    progress_emitter = ProgressEmitter

    def logical_key(self):
        return 'discord-turn-result:' + self.execution.handle.execution_id

    def _native_readiness(self, cursor, route):
        return None if route['binding_state'] == 'active' else 'endpoint_unavailable'

    def _delivery_condition(self, route):
        return 'native'

    async def effective_capabilities(self, endpoint):
        self._endpoint(endpoint)
        return EffectiveCapabilities(endpoint, 0, {})

    def _parse_reply(self, cursor, text):
        return MessageBody((TextNode(0, text),))

    def _render(self, cursor, body):
        return render_plan(body, self.endpoint)

    _render_fragment = _render
