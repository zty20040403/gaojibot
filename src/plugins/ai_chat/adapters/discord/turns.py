"""Discord evidence and rendering bound to the shared turn consumer."""
from dataclasses import replace

from ...application.commands import CommandPolicy, CommandResult, CommandServices, dispatch_command, parse_command
from ...application.conversation_control import receipt_result
from ...application.turn_consumer import TurnConsumer, build_turn_orchestrator
from ...model_billing import foreground
from ...model_catalog import SUPPORTED_REASONING_EFFORTS
from ...message_ir import MessageBody, TextNode
from ...platform_delivery import executions
from ...platform_delivery.executions import ExecutionBinding, ExecutionLifecycle, begin_execution
from ...platform_delivery.turn_platform import TransportState
from ...platform_types import ActorKey, EndpointKey
from .notes import NOTES
from .renderer import render_plan
from .turn_platform import DiscordTurnPlatform


def notice(cursor, outbox, token, row, now, prefix, text):
    endpoint = EndpointKey.parse(row['endpoint_key'])
    outbox.enqueue(token, rendered=render_plan(MessageBody((TextNode(0, text),)), endpoint),
        requester=ActorKey.parse(row['requester_actor_key']), logical_key=prefix + row['execution_id'],
        source_scope_key=row['scope_key'], source_native_message_id=row['source_native_message_id'],
        source_canonical_message_id=row['canonical_message_id'], expires_at=now + 300, transaction_cursor=cursor)


class DiscordTurns(TurnConsumer):
    def __init__(self, runtime, token, app, *, orchestrator=None):
        self.runtime, self.app = runtime, app
        media = runtime.services.media_service
        files = runtime.services.file_service
        super().__init__(token=token, store=runtime.store, outbox=runtime.outbox, journal=runtime.journal,
            database_calls=runtime._calls, lease_calls=runtime._lease_calls,
            orchestrator=orchestrator or build_turn_orchestrator(app, scope_enabled=lambda scope: True,
                billing_factory=foreground(runtime, app), notes=NOTES,
                media_factory=media.foreground if media else None,
                generation_factory=files.generation.foreground if files else None), usage=app.usage_store,
            sender_wake=runtime.sender.wake)

    def _load_input(self, cursor, **kwargs):
        inbound = executions.load_turn_input(cursor, **kwargs,
            reply_target=lambda cursor, handle, row: row['reply_to_native_message_id'],
            from_bot_owner=lambda cursor, handle: handle.endpoint.kind == 'private' and self.store.identity.host_owner(handle.actor))
        return replace(inbound, platform_role=self.store.source_role(cursor, inbound.endpoint, inbound.actor,
            kwargs['handle'].canonical_message_id, now=kwargs['now']))

    def _lifecycle(self, decision, inbound):
        async def fit_reply(text, trace):
            return text

        life = ExecutionLifecycle(token=self.token, handle=decision.handle, admission=self.store.admitted,
            transactions=self.outbox.deliveries, journal=self.journal, database_calls=self._calls,
            reply_body=lambda cursor, endpoint, text: MessageBody((TextNode(0, text),)), fit_reply=fit_reply,
            scope_abort_notice=lambda cursor, outbox, token, row, now: notice(cursor, outbox, token, row, now,
                'scope-abort:', '刚才那条没回上，麻烦再说一次'), usage=self.usage,
            shutting_down=lambda: self.runtime._stopping)
        life.journal_turn_id = decision.journal_turn_id
        life.scope_retry = decision.reason == 'scope_retried'
        life.platform = DiscordTurnPlatform(inbound,
            execution=ExecutionBinding(self.token, decision.handle, self.store.admitted), outbox=self.outbox,
            database_calls=self._calls, sender_wake=self.sender_wake,
            transport_state=lambda: TransportState(inbound.endpoint.account, True, self.runtime.authenticated))
        life.platform.application_services = self.runtime.services
        return life

    async def _execute_command(self, life, inbound, text):
        request = parse_command(text)

        def begin():
            with self.outbox.deliveries.transaction() as cursor:
                begin_execution(cursor, token=self.token, handle=life.handle, now=int(self.clock()),
                    admission=self.store.admitted, journal_turn_id=None)
        await self._calls(begin)

        async def guarded(function, *args):
            def effect():
                with life.effect_scope(inbound):
                    return function(*args)
            return await self._calls(effect)

        async def policy(current):
            def read():
                with life.effect_scope(current) as cursor:
                    owner = self.store.identity.host_owner(current.actor)
                    role = self.store.source_role(cursor, current.endpoint, current.actor,
                        life.handle.canonical_message_id, now=int(self.clock()))
                    profile = self.app.model_catalog.resolve_preference(
                        self.app.model_preferences.get_conversation_default(current.endpoint.scope)
                        or self.app.settings.model_profile_for_scope(current.endpoint.scope))
                    return CommandPolicy(models=tuple(p.name for p in self.app.model_catalog.profiles if p.configured),
                        efforts=tuple(SUPPORTED_REASONING_EFFORTS), default_model=profile.name,
                        default_effort=profile.reasoning_effort or '', allow_model_read=True,
                        allow_model_change=owner, allow_group_default=owner or role in {'owner', 'admin'},
                        allow_effort_read=True, allow_effort_change=True, shared_model=True)
            return await self._calls(read)

        async def control(current, parsed):
            def read():
                with life.effect_scope(current) as cursor:
                    return receipt_result(cursor, life.handle.inbox_id, parsed)
            return await self._calls(read)

        services = CommandServices(running_tasks=self.app.running_tasks,
            model_preferences=self.app.model_preferences, reasoning_preferences=self.app.reasoning_preferences,
            host_policy=policy, db_call=guarded, conversation_control=control)
        result = await dispatch_command(request, inbound, services=services) if request else CommandResult('unsupported', '此入口暂不支持该命令。')
        await life.finish(turn_id=None, status='succeeded', trace=None, final_text=result.text,
                          error_code='', scope_key=inbound.scope.key)

    def _drain_mid_turn_lines(self, handle, items):
        return []

    def _turn_failed_notice(self, cursor, row, now):
        notice(cursor, self.outbox, self.token, row, now, 'turn-error:', '这次处理失败了，请再试一次。')

    def _observe_abort(self, outcome):
        self.runtime.logger.warning('Discord turn lease lost: %s', outcome)
