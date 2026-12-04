"""One capability-aware catalog for account-bound turns."""

from functools import cache

from ..ai_tools import ToolDefinition
from .registry import ToolRegistry
from .state import ToolContext, structured_tool_source


@cache
def _base_registry() -> ToolRegistry:
    from .browser_takeover import HANDLERS as TAKEOVER_HANDLERS
    from .voice_call import HANDLERS as VOICE_CALL_HANDLERS
    from .history import HANDLERS as HISTORY_HANDLERS
    from .memory import HANDLERS as MEMORY_HANDLERS
    from .sources import HANDLERS as SOURCE_HANDLERS
    from .stickers import HANDLERS as STICKER_HANDLERS
    from .owned_sandbox import HANDLERS as OWNED_SANDBOX_HANDLERS
    from .image_gen import HANDLERS as IMAGE_GEN_HANDLERS
    from .progress import HANDLERS as PROGRESS_HANDLERS
    from .promises import HANDLERS as PROMISE_HANDLERS
    from .recall import HANDLERS as RECALL_HANDLERS
    from .background import HANDLERS as BACKGROUND_HANDLERS
    from .schedules import HANDLERS as SCHEDULE_HANDLERS

    return ToolRegistry(handler for handler in (
        *HISTORY_HANDLERS, *MEMORY_HANDLERS, *SOURCE_HANDLERS, *STICKER_HANDLERS,
        *OWNED_SANDBOX_HANDLERS, *TAKEOVER_HANDLERS, *IMAGE_GEN_HANDLERS, *PROGRESS_HANDLERS, *PROMISE_HANDLERS,
        *RECALL_HANDLERS, *BACKGROUND_HANDLERS, *SCHEDULE_HANDLERS, *VOICE_CALL_HANDLERS
    ) if handler.platform_neutral)


def neutral_registry_for(context: ToolContext) -> ToolRegistry:
    """Catalog for an actual structured inbound, with fail-closed gates."""
    if structured_tool_source(context) is None or context.platform is None:
        raise ValueError("neutral tool registry requires inbound and platform")
    session = getattr(context.platform, 'media_session', None)
    registry = _base_registry()
    return session.register_tools(registry, context) if session is not None else registry


registry_for = neutral_registry_for


def available_tools(context: ToolContext) -> list[ToolDefinition]:
    return registry_for(context).definitions(context)


__all__ = ["ToolDefinition", "available_tools", "registry_for", "neutral_registry_for"]
