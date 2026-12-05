"""Frozen Discord text plans; all native mentions are disabled on the wire."""
from dataclasses import dataclass

from src.discord_api.markdown import render_markdown, split_message
from ...message_ir import MessageBody, TextNode, render_prompt_text


@dataclass(frozen=True)
class RenderedPlan:
    endpoint: object
    texts: tuple[str, ...]
    status: str = 'ready'

    @property
    def bodies(self):
        return tuple(MessageBody((TextNode(0, text),)) for text in self.texts)


def render_plan(body, endpoint, **_):
    return RenderedPlan(endpoint, tuple(split_message(render_markdown(render_prompt_text(body)))))
