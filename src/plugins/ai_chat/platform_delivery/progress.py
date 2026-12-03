"""Execution-bound progress messages use the same outbox as final answers."""
from dataclasses import dataclass

from ..delivery_types import digest, stable_json
from ..platform_types import ActorKey, EndpointKey
from ..tool_invocation import active_tool_step


@dataclass(frozen=True)
class ProgressContext:
    source_key: str
    endpoint: EndpointKey
    actor: ActorKey
    scope_key: str
    deadline_at: int
    native_message_id: str = ""
    canonical_message_id: int | None = None


class ProgressEmitter:
    def __init__(self, *, token, outbox, current, database_calls, wake=None):
        self.token, self.outbox, self.current = token, outbox, current
        self.database_calls, self.wake = database_calls, wake

    def _queue(self, text, step):
        now = int(self.outbox.clock())
        with self.outbox.deliveries.transaction() as cursor:
            context = self.current(cursor, now)
            ref = self.outbox.enqueue(self.token,
                rendered=self._render(context, text),
                requester=context.actor, logical_key=self.key_prefix+digest(stable_json(
                    [context.source_key, text] if step is None else [context.source_key, *step, text])),
                source_scope_key=context.scope_key, source_native_message_id=context.native_message_id,
                source_canonical_message_id=context.canonical_message_id, purpose='progress',
                expires_at=context.deadline_at, transaction_cursor=cursor)
            return {'ok':True, 'status':'enqueued' if ref.created else 'already_reported'}

    async def say(self, text):
        if not isinstance(text, str) or not text.strip():
            return {'ok':False, 'reason':'progress_text_empty'}
        try:
            result = await self.database_calls(self._queue, text.strip()[:self.max_chars], active_tool_step.get())
        except Exception as error:
            self._enqueue_failed(error)
            return {'ok':False, 'reason':'progress_unavailable'}
        if self.wake is not None:
            self.wake()
        return result

    async def report(self, text):
        await self.say(text)
