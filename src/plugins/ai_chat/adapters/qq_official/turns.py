"""Direct asyncio execution for official QQ turns and commands."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import time

from src.plugins.ai_chat.agent_loop import summarize_reply
from src.plugins.ai_chat.application.commands import CommandPolicy, CommandServices
from src.plugins.ai_chat.application.turn_consumer import TurnConsumer, build_turn_orchestrator
from src.plugins.ai_chat.ledger import MessageLedger
from src.plugins.ai_chat.message_ir import MessageBody, TextNode
from src.plugins.ai_chat.model_catalog import SUPPORTED_REASONING_EFFORTS
from src.plugins.ai_chat.observability import telemetry
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey, InboundMessage
from src.plugins.ai_chat.timeline import render_line

from .commands import guarded_services, route_command, usage_callback
from ...platform_delivery.conversation_control import permitted
from ...platform_delivery.lease import assert_epoch
from .official_metrics import observe
from .renderer import render_plan
from .turn_platform import OfficialTurnPlatform
from ...platform_delivery import executions
from ...platform_delivery.executions import (
    ExecutionBinding, ExecutionHandle, ExecutionLifecycle, begin_execution,
)
from ...platform_delivery.turn_platform import TransportState

_turn_observation = ContextVar("qq_turn_observation", default=None)
logger = logging.getLogger(__name__)


def _current_reply(cursor, handle: ExecutionHandle, message):
    expected = message["reply_to_native_message_id"]
    if not expected:
        return None
    source = cursor.execute("""SELECT ref_msg_idx FROM qq_official_messages
        WHERE account_key=? AND endpoint_key=? AND native_message_id=?
          AND canonical_message_id=? AND direction='inbound'""",
        (handle.endpoint.account.key, handle.endpoint.key, message["native_message_id"],
         handle.canonical_message_id)).fetchone()
    if source is None or not source["ref_msg_idx"]:
        return None
    targets = cursor.execute("""SELECT i.native_message_id,i.canonical_message_id,i.ambiguous,
        q.canonical_message_id AS mapped_id,m.source_endpoint_key,m.native_message_id AS ledger_native
        FROM qq_official_message_indexes i LEFT JOIN qq_official_messages q
          ON q.account_key=i.account_key AND q.endpoint_key=i.endpoint_key AND q.native_message_id=i.native_message_id
        LEFT JOIN messages m ON m.canonical_message_id=i.canonical_message_id
        WHERE i.account_key=? AND i.endpoint_key=? AND i.index_value=? AND i.index_kind IN ('msg_idx','ref_idx')""",
        (handle.endpoint.account.key, handle.endpoint.key, source["ref_msg_idx"])).fetchall()
    if not targets or any(
        row["ambiguous"] or row["native_message_id"] != expected or row["canonical_message_id"] is None
        or row["mapped_id"] != row["canonical_message_id"] or row["source_endpoint_key"] != handle.endpoint.key
        or row["ledger_native"] != expected for row in targets
    ):
        return None
    return expected


def load_turn_input(cursor, *, token, handle: ExecutionHandle, now: int, admission, authority) -> InboundMessage:
    return executions.load_turn_input(cursor, token=token, handle=handle, now=now, admission=admission,
        reply_target=_current_reply,
        from_bot_owner=lambda cursor, handle: handle.endpoint.kind == "private" and authority.configured_owner(handle.actor) is not None)


class OfficialTurnLifecycle(ExecutionLifecycle):
    async def begin(self, *, inbound, selected_profile, objective, prompt_version):
        observation = _turn_observation.get()
        if observation is not None:
            observation.update(kind=inbound.endpoint.kind, model=selected_profile.model, profile=selected_profile.name)
            logger.info("QQ turn start kind=%s model=%s profile=%s",
                        inbound.endpoint.kind, selected_profile.model, selected_profile.name)

        return await super().begin(inbound=inbound, selected_profile=selected_profile,
                                   objective=objective, prompt_version=prompt_version)

    async def finish(self, *, turn_id, status, trace, final_text, error_code, scope_key):
        observation = _turn_observation.get()
        if observation is not None:
            observation["status"] = status
            if trace is not None:
                observation.update(model=trace.model, profile=trace.profile,
                                   tools=sum(1 for message in trace.messages if message.get("role") == "tool"))
        return await super().finish(turn_id=turn_id, status=status, trace=trace, final_text=final_text,
                                    error_code=error_code, scope_key=scope_key)


def enqueue_turn_notice(cursor, outbox, token, row, now, prefix, text):
    endpoint = EndpointKey.parse(row['endpoint_key'])
    outbox.enqueue(token, rendered=render_plan(MessageBody((TextNode(0, text),)), endpoint),
        requester=ActorKey.parse(row['requester_actor_key']), logical_key=prefix + row['execution_id'],
        source_scope_key=row['scope_key'], source_native_message_id=row['source_native_message_id'],
        source_canonical_message_id=row['canonical_message_id'], expires_at=now + 300, transaction_cursor=cursor)


class OfficialTurnConsumer(TurnConsumer):
    def __init__(self, *, token, store, outbox, journal, database_calls, lease_calls,
                 orchestrator, command_services, transport_state, usage=None,
                 sender_wake=None, policy=None, clock=time.time,
                 model_timeout_seconds=600, business_services=None, rest_provider=None, file_provider=None,
                 operations_owners=frozenset(), shutting_down=lambda: False, observer=None, application_services=None):
        super().__init__(token=token, store=store, outbox=outbox, journal=journal,
            database_calls=database_calls, lease_calls=lease_calls, orchestrator=orchestrator,
            usage=usage, sender_wake=sender_wake, clock=clock,
            model_timeout_seconds=model_timeout_seconds, operations_owners=operations_owners)
        self.command_services, self.transport_state = command_services, transport_state
        self.policy, self.business_services = policy, business_services
        self.rest_provider, self.file_provider = rest_provider, file_provider
        self.observer, self.shutting_down = observer, shutting_down
        self.application_services = application_services

    def _drain_mid_turn_lines(self, handle: ExecutionHandle, items: list[object]) -> list[str]:
        lines: list[str] = []
        with self.outbox.deliveries.transaction() as cursor:
            assert_epoch(cursor, self.token)
            for item in items:
                item_inbox = str(getattr(item, "inbox_id", "") or "")
                if not item_inbox:
                    continue
                row = cursor.execute(
                    """SELECT i.canonical_message_id, i.trigger_requested
                       FROM qq_official_inbound_events i
                       WHERE i.inbox_id=? AND i.account_key=? AND i.endpoint_key=?""",
                    (item_inbox, self.token.account_key, handle.endpoint.key),
                ).fetchone()
                if row is None or row["canonical_message_id"] is None:
                    continue
                cid = int(row["canonical_message_id"])
                if not permitted(cursor, handle.endpoint, canonical=cid):
                    continue
                msg_row = MessageLedger._message_row(cursor, cid)
                if msg_row is None:
                    continue
                msg = MessageLedger._row_to_message(msg_row)
                if msg.direction != "inbound":
                    continue
                reason = str(getattr(item, "proactive_reason", "") or "").strip()
                rendered = render_line(msg, max_chars=2000)
                if reason:
                    lines.append(f"[判定：{reason}]\n{rendered}")
                elif row["trigger_requested"] and handle.endpoint.kind == "group":
                    lines.append(f"{rendered}（@你）")
                else:
                    lines.append(rendered)
        return lines

    async def __call__(self, source):
        observation = dict(kind=None, model="", profile="", tools=0, status="crashed")
        mark = _turn_observation.set(observation)
        started = time.monotonic()
        try:
            return await self._run(source)
        finally:
            if observation["kind"] is not None:
                elapsed = time.monotonic() - started
                labels = dict(platform="qq-official", kind=observation["kind"], status=observation["status"])
                telemetry.turns.labels(**labels).inc()
                telemetry.turn_duration.labels(**labels).observe(elapsed)
                logger.info("QQ turn end kind=%s seconds=%.2f status=%s model=%s profile=%s tools=%d",
                            observation["kind"], elapsed, observation["status"], observation["model"],
                            observation["profile"], observation["tools"])
            _turn_observation.reset(mark)

    def _lifecycle(self, decision, inbound):
        handle, admission = decision.handle, self.store.admitted
        from .mentions import parse_mention_body

        async def fit_reply(text, trace):
            profile = trace.profile if trace is not None and trace.profile else None
            return await life.platform.fit_reply(text, summarize=lambda text: summarize_reply(text, profile=profile))

        def scope_abort_notice(cursor, outbox, token, row, now):
            enqueue_turn_notice(cursor, outbox, token, row, now, 'scope-abort:', '刚才那条没回上，麻烦再说一次')

        life = OfficialTurnLifecycle(
            token=self.token, handle=handle, admission=admission,
            transactions=self.outbox.deliveries, journal=self.journal,
            reply_body=parse_mention_body, fit_reply=fit_reply, scope_abort_notice=scope_abort_notice,
            database_calls=self._calls, usage=self.usage, clock=self.clock, shutting_down=self.shutting_down,
        )
        life.journal_turn_id = decision.journal_turn_id
        life.scope_retry = decision.reason == 'scope_retried'
        binding = ExecutionBinding(self.token, handle, admission)
        platform = OfficialTurnPlatform(
            inbound, execution=binding, outbox=self.outbox, database_calls=self._calls,
            transport_state=self.transport_state, sender_wake=self.sender_wake,
            policy=self.policy, clock=self.clock, rest_provider=self.rest_provider,
            file_provider=self.file_provider,
        )
        platform.application_services = self.application_services
        life.platform = platform
        return life

    async def _execute_command(self, life, inbound, text):
        platform, handle = life.platform, life.handle
        async def admitted(_inbound):
            await life.assert_current()
            return True

        async def before_effect(_name, _inbound):
            def begin():
                with self.outbox.deliveries.transaction() as cursor:
                    begin_execution(cursor, token=self.token, handle=handle,
                                    now=int(self.clock()), admission=life.admission, journal_turn_id=None)
            await self._calls(begin)

        services = self.command_services(life, inbound) if callable(self.command_services) else self.command_services
        result = await route_command(
            text, inbound, services=services, admission=admitted, before_effect=before_effect,
            services_factory=(lambda: self.business_services(life, inbound, platform, services))
            if self.business_services is not None else None,
        )
        if result.kind != "reply" or result.result is None:
            await life.close_interrupted("command_route_suppressed")
            return {"status": "suppressed"}
        await life.finish(turn_id=None, status="succeeded", trace=None,
                          final_text=result.result.text, error_code="", scope_key=inbound.scope.key)

    def _load_input(self, cursor, **kwargs):
        return load_turn_input(cursor, authority=self.store.authority, **kwargs)

    def _turn_failed_notice(self, cursor, row, now):
        enqueue_turn_notice(cursor, self.outbox, self.token, row, now, 'turn-error:', '这次处理失败了，请再试一次。')

    def _observe_abort(self, outcome):
        observe(self.observer, 'turn_abort', outcome)


def build_turn_consumer(runtime, token, app):
    def scope_enabled(scope):
        if scope.account != runtime.loaded.account:
            return False
        if app.model_preferences.get_scope_enabled_override(scope) is False:
            return False
        endpoint = EndpointKey(scope.account, scope.kind, scope.native_conversation_id)
        with runtime.deliveries.transaction() as cursor:
            assert_epoch(cursor, token)
            row = cursor.execute("SELECT binding_state,membership_state FROM qq_official_endpoints WHERE endpoint_key=?",
                                 (endpoint.key,)).fetchone()
            return bool(row and row["membership_state"] == "present"
                        and (row["binding_state"] == "active" if endpoint.kind == "group"
                             else row["binding_state"] != "revoked"))

    from ...model_billing import foreground
    from .notes import NOTES
    service_options = {"scope_enabled": scope_enabled, "billing_factory": foreground(runtime, app), "notes": NOTES}
    media = runtime.services.media_service
    if media is not None:
        service_options["media_factory"] = media.foreground
    files = runtime.services.file_service
    if files is not None:
        service_options["generation_factory"] = files.generation.foreground
    agents = runtime.services.agent_service
    orchestrator = build_turn_orchestrator(app, **service_options)

    def command_services(life, inbound):
        active_cursor = ContextVar("official_command_cursor", default=None)

        @contextmanager
        def effect_scope(current):
            with life.effect_scope(current) as cursor:
                marker = active_cursor.set(cursor)
                try:
                    yield cursor
                finally:
                    active_cursor.reset(marker)

        def policy(cursor):
            profiles = tuple(profile.name for profile in app.model_catalog.profiles if profile.configured)
            owner = runtime.store.authority.owner_for_actor(cursor, inbound.endpoint, inbound.actor)
            role = ""
            if inbound.endpoint.kind == "group":
                from .message_roles import source_role
                role = source_role(
                    cursor, inbound.endpoint, inbound.actor,
                    life.handle.canonical_message_id, now=int(runtime.store.clock()),
                )
            preference = (app.model_preferences.get_conversation_default(inbound.endpoint.scope)
                          or app.settings.model_profile_for_scope(inbound.endpoint.scope))
            profile = app.model_catalog.resolve_preference(preference)
            efforts = tuple(SUPPORTED_REASONING_EFFORTS) if profile.configured and profile.provider in {"openai", "cliproxy"} else ()
            auto_effort = bool(getattr(app.settings, "reasoning_router_profile", "") and profile.reasoning_effort and efforts)
            return CommandPolicy(
                models=profiles, efforts=efforts, default_model=profile.name,
                default_effort=profile.reasoning_effort or "",
                allow_model_read=True, allow_model_change=owner is not None,
                allow_effort_read=True, allow_effort_change=True,
                allow_group_default=(owner is not None or role in {"owner", "admin"}),
                auto_effort=auto_effort,
                shared_model=True,
            )

        async def host_policy(_inbound):
            def read():
                with life.effect_scope(inbound) as cursor:
                    return policy(cursor)
            return await runtime._calls(read)

        tasks = app.running_tasks
        if agents is not None:
            from ...application.background_agents import AgentCommands
            tasks = AgentCommands(tasks, agents)

        async def browser(current, request):
            def authorize(cursor):
                source = life.command_source(cursor, current)
                if request.name == "logout" and current.endpoint.kind == "group":
                    from .message_roles import source_role
                    role = source_role(cursor, current.endpoint, current.actor,
                                       source["canonical_message_id"], now=int(runtime.store.clock()))
                    if role not in {"owner", "admin"} and runtime.store.authority.owner_for_actor(cursor, current.endpoint, current.actor) is None:
                        raise PermissionError("browser_logout_denied")
                return source
            return await agents.vm_lifecycle.browser.command(current, request, authorize=authorize, key=life.handle.execution_id)

        from .config_commands import command as config_command
        from .persona_commands import command as persona_command
        from .status_commands import command as status_command
        from .background_commands import command as background_command
        services = CommandServices(
            running_tasks=tasks, config=config_command(runtime, life, app), status=status_command(runtime, life, app),
            persona=persona_command(runtime, life, app),
            model_preferences=app.model_preferences, reasoning_preferences=app.reasoning_preferences,
            host_policy=host_policy, usage=usage_callback(runtime.deliveries.transaction, runtime._calls),
            browser=browser if agents is not None and agents.vm_lifecycle is not None else None,
            background=(background_command(runtime, life, app, agents)
                        if getattr(agents, 'model_settings', None) is not None else None),
        )
        return guarded_services(services, inbound, effect_scope=effect_scope, database_call=runtime._calls)

    def transport_state():
        gateway = runtime._gateway
        return TransportState(runtime.loaded.account, runtime.loaded.credentials is not None,
                              runtime._token is token and gateway is not None and gateway.state == "ready")

    from .business_commands import build_business_services
    return OfficialTurnConsumer(
        operations_owners=app.settings.sandbox_operations_owners, observer=getattr(runtime, 'observer', None),
        shutting_down=lambda: runtime._stopping or runtime._gateway is None,
        token=token, store=runtime.store, outbox=runtime.outbox, journal=runtime.journal,
        database_calls=runtime._calls, lease_calls=runtime._lease_calls,
        orchestrator=orchestrator, command_services=command_services,
        business_services=build_business_services(runtime, app),
        policy=runtime.loaded.delivery.turn_policy(), transport_state=transport_state,
        usage=app.usage_store, sender_wake=lambda: runtime.sender.wake() if runtime.sender is not None else None,
        clock=runtime.store.clock,
        rest_provider=lambda: runtime.sender.rest if runtime.sender is not None else None,
        file_provider=lambda: runtime.services.file_service,
        application_services=runtime.services,
    )
