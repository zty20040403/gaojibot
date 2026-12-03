"""Direct asyncio execution for official QQ turns and commands."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
import json
import logging
import time
import traceback

from src.plugins.ai_chat.agent_loop import FinalStreamState, summarize_reply
from src.plugins.ai_chat.background_tools import workspace_owner
from src.plugins.ai_chat.scope_lease import ScopeLeaseBusy
from src.plugins.ai_chat.application.commands import CommandPolicy, CommandServices
from src.plugins.ai_chat.application.platform_chat import PlatformChatService
from src.plugins.ai_chat.application.platform_conversation import build_platform_chat_orchestrator
from src.plugins.ai_chat.conversation_scope import ConversationScope
from src.plugins.ai_chat.execution_control import LeaseLost as ToolLeaseLost
from src.plugins.ai_chat.ledger import MessageLedger
from src.plugins.ai_chat.message_ir import MediaNode, MessageBody, TextNode, body_from_json, body_to_json
from src.plugins.ai_chat.model_catalog import SUPPORTED_REASONING_EFFORTS
from src.plugins.ai_chat.observability import telemetry
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey, InboundMessage
from src.plugins.ai_chat.timeline import render_line

from .commands import guarded_services, route_command, usage_callback
from ...platform_delivery.conversation_control import permitted
from ...platform_delivery.lease import LeaseLost, assert_epoch
from .official_metrics import observe
from .renderer import render_plan
from ...reply_paragraphs import ReplyStream
from ...execution_control import guarded_wait
from .turn_platform import OfficialTurnPlatform
from ...platform_delivery import executions
from ...platform_delivery.executions import (
    ExecutionBinding, ExecutionError, ExecutionFenceLost, ExecutionHandle, ExecutionLifecycle,
    assert_execution_current, begin_execution, claim_execution, renew_execution, release_execution,
)
from ...platform_delivery.turn_platform import TransportState

_turn_observation = ContextVar("qq_turn_observation", default=None)
logger = logging.getLogger(__name__)


class TurnInputError(RuntimeError):
    """Fixed diagnostic only."""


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
    assert_execution_current(cursor, token=token, handle=handle, now=now, admission=admission)
    row = cursor.execute("""SELECT m.*,i.event_id,i.received_at,i.trigger_requested
        FROM messages m JOIN qq_official_inbound_events i ON i.canonical_message_id=m.canonical_message_id
        WHERE i.inbox_id=? AND i.account_key=? AND i.endpoint_key=? AND m.canonical_message_id=?""",
        (handle.inbox_id, token.account_key, handle.endpoint.key, handle.canonical_message_id)).fetchone()
    if row is None:
        raise TurnInputError("turn_source_unavailable")
    try:
        body = body_from_json(row["body_json"])
        if json.loads(body_to_json(body)) != json.loads(row["body_json"]):
            raise ValueError
        scope = ConversationScope.from_key(handle.scope_key)
    except (TypeError, ValueError):
        raise TurnInputError("turn_source_body_invalid") from None
    return InboundMessage(
        endpoint=handle.endpoint, actor=handle.actor, event_id=row["event_id"],
        native_message_id=row["native_message_id"], sender_display=row["sender_display"],
        platform_role="", body=body, mentions_bot=bool(row["trigger_requested"]),
        reply_to_native_message_id=_current_reply(cursor, handle, row),
        occurred_at=row["occurred_at"], reply_credential=None,
        canonical_scope=scope if scope != handle.endpoint.scope else None,
        route_epoch=handle.route_epoch,
        from_bot_owner=handle.endpoint.kind == "private" and authority.configured_owner(handle.actor) is not None,
    )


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


class OfficialTurnConsumer:
    def __init__(self, *, token, store, outbox, journal, database_calls, lease_calls,
                 orchestrator, command_services, transport_state, usage=None,
                 sender_wake=None, policy=None, clock=time.time,
                 model_timeout_seconds=600, business_services=None, rest_provider=None, file_provider=None,
                 operations_owners=frozenset(), shutting_down=lambda: False, observer=None):
        if type(model_timeout_seconds) is not int or not 1 <= model_timeout_seconds <= 3600:
            raise ValueError("invalid_model_timeout")
        self.token, self.store, self.outbox = token, store, outbox
        self.journal, self._calls, self.orchestrator = journal, database_calls, orchestrator
        self._lease_calls = lease_calls
        self.command_services, self.transport_state, self.usage = command_services, transport_state, usage
        self.sender_wake, self.policy, self.clock = sender_wake, policy, clock
        self.model_timeout_seconds = model_timeout_seconds
        self.business_services = business_services
        self.rest_provider = rest_provider
        self.file_provider = file_provider
        self.operations_owners = operations_owners
        self.observer = observer
        self.shutting_down = shutting_down

    @staticmethod
    def _unpack(source) -> tuple[str, tuple[int, ...], str, object]:
        if isinstance(source, str):
            return source, (), "", None
        payload = getattr(source, "payload", None)
        if isinstance(payload, dict):
            inbox_id = str(payload.get("inbox_id") or "")
            batch_ids = tuple(payload.get("batch_message_ids", ()))
        else:
            inbox_id = str(getattr(source, "inbox_id", ""))
            batch_ids = tuple(getattr(source, "batch_message_ids", ()))
        proactive_reason = str(getattr(source, "proactive_reason", "") or "").strip()
        mid_turn = getattr(source, "mid_turn_pending", None)
        return inbox_id, batch_ids, proactive_reason, mid_turn

    def _prepare(self, inbox_id: str, batch_ids: tuple[int, ...], proactive_reason: str, resuming_execution_id):
        now = int(self.clock())
        with self.outbox.deliveries.transaction() as cursor:
            row = cursor.execute("""SELECT i.received_at,i.turn_text,i.turn_text_version,x.deadline_at,x.execution_kind,x.checkpoint_json
                FROM qq_official_inbound_events i JOIN messages m ON m.canonical_message_id=i.canonical_message_id
                LEFT JOIN qq_official_turn_executions x ON x.inbox_id=i.inbox_id
                WHERE i.inbox_id=? AND i.account_key=?""",
                (inbox_id, self.token.account_key)).fetchone()
            if row is None:
                raise ExecutionError("turn_source_unavailable")
            if row["turn_text_version"] != 1 or not isinstance(row["turn_text"], str):
                raise ExecutionError("turn_input_unavailable")
            text = row["turn_text"]
            kind = "command" if text.lstrip().startswith(("/", "!")) else "chat"
            if row["execution_kind"] is not None and row["execution_kind"] != kind:
                raise ExecutionError("turn_parser_identity_conflict")
            deadline = row["deadline_at"] or row["received_at"] + self.outbox.max_wait_seconds
            decision = claim_execution(
                cursor, token=self.token, inbox_id=inbox_id, now=now,
                deadline_at=deadline, admission=self.store.admitted, execution_kind=kind, resuming_execution_id=resuming_execution_id,
            )
            if decision.handle is None:
                if resuming_execution_id is not None:
                    closed = cursor.execute('''UPDATE qq_official_turn_executions SET state='cancelled',reason_code=?,
                        updated_at=?,checkpoint_json=NULL WHERE execution_id=? AND account_fencing_epoch<?
                        AND state IN ('executing','prepared') RETURNING journal_turn_id''',
                        (decision.reason, now, resuming_execution_id, self.token.epoch)).fetchone()
                    if closed and closed['journal_turn_id'] is not None:
                        self.journal.finish_turn(closed['journal_turn_id'], status='aborted', finished_at=now, transaction_cursor=cursor)
                return decision, None, None, None
            inbound = load_turn_input(
                cursor, token=self.token, handle=decision.handle, now=now, admission=self.store.admitted,
                authority=self.store.authority,
            )
            checkpoint = None
            if resuming_execution_id and row['checkpoint_json'] is not None:
                checkpoint = json.loads(row['checkpoint_json'])
                batch_ids, proactive_reason = checkpoint['source']
            elif kind == 'chat' and workspace_owner(inbound.endpoint) not in self.operations_owners:
                checkpoint = {'source': [batch_ids, proactive_reason], 'loop': None}
                cursor.execute('UPDATE qq_official_turn_executions SET checkpoint_json=? WHERE execution_id=?',
                               (json.dumps(checkpoint, ensure_ascii=False), decision.handle.execution_id))
            if kind == "chat" and (batch_ids or any(isinstance(n, MediaNode) for n in inbound.body.nodes)):
                lines = []
                for canonical in batch_ids or (decision.handle.canonical_message_id,):
                    message_row = MessageLedger._message_row(cursor, canonical)
                    if message_row is None:
                        raise ExecutionError("batch_source_unavailable")
                    message = MessageLedger._row_to_message(message_row)
                    if (message.scope_key != inbound.scope.key or message.source_endpoint_key != inbound.endpoint.key
                            or message.sender_actor_key != inbound.actor.key or message.direction != "inbound"):
                        raise ExecutionError("batch_source_mismatch")
                    lines.append(render_line(message))
                text = ("[连续消息，请合起来回答一次]\n" if batch_ids else "") + "\n".join(lines)
                inbound = replace(inbound, batch_message_ids=batch_ids)
            if kind == "chat" and proactive_reason:
                text = f"[判定：{proactive_reason}]\n{text}"
            return decision, inbound, text, checkpoint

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

    async def _run(self, source):
        inbox_id, batch_ids, proactive_reason, mid_turn = self._unpack(source)
        resume = getattr(source, 'resuming_execution_id', None)
        previous = None
        while True:
            try:
                decision, inbound, text, checkpoint = await self._calls(self._prepare, inbox_id, batch_ids, proactive_reason, resume)
            except ScopeLeaseBusy:
                await asyncio.sleep(1)
                continue
            except (Exception, ToolLeaseLost) as exc:
                if previous is None:
                    raise
                logger.warning('QQ turn retry preparation failed: %s', type(exc).__name__)
                return await self._lease_abort(previous)
            if decision.handle is None:
                if previous is not None:
                    return await self._lease_abort(previous)
                return {'status': decision.state, 'reason': decision.reason}
            life = self._lifecycle(decision, inbound)
            result = await self._attempt(life, inbound, text, checkpoint, mid_turn)
            if result['status'] != 'retried':
                return result
            previous, resume = life, life.handle.execution_id

    async def _attempt(self, life, inbound, text, checkpoint, mid_turn):
        handle = life.handle
        try:
            args = life, inbound, text, checkpoint, mid_turn
            if handle.execution_kind != 'chat':
                return await self._execute(*args)
            result = await guarded_wait(self._execute(*args), lambda: self._lease_calls(self._renew, handle),
                                        timeout=None, interval=executions.TURN_LEASE_SECONDS / 3)
            if result['status'] == 'scope_retry_failed':
                return await self._lease_abort(life, 'scope_retry_failed')
            return result
        except asyncio.CancelledError:
            try:
                await life.close_interrupted('turn_cancelled_or_owner_lost')
            except (LeaseLost, ExecutionFenceLost):
                pass
            raise
        except (ScopeLeaseBusy, ToolLeaseLost, LeaseLost):
            return await self._lease_abort(life)
        except Exception as error:
            logger.warning("QQ turn error=%s frames=%s", type(error).__name__,
                           [(frame.name, frame.lineno) for frame in traceback.extract_tb(error.__traceback__)[-4:]])

            if life.scope_retry:
                return await self._lease_abort(life, 'scope_retry_failed')
            await life.close_interrupted()

            def report():
                now = int(self.clock())
                with self.outbox.deliveries.transaction() as cursor:
                    row = cursor.execute("SELECT * FROM qq_official_turn_executions WHERE inbox_id=?",
                                         (handle.inbox_id,)).fetchone()
                    if row is None or row['execution_revision'] != handle.execution_revision or row['account_fencing_epoch'] != self.token.epoch:
                        return
                    if not permitted(cursor, handle.endpoint, canonical=row["canonical_message_id"],
                                     commands=row["execution_kind"] == "command"):
                        return
                    enqueue_turn_notice(cursor, self.outbox, self.token, row, now, 'turn-error:', '这次处理失败了，请再试一次。')
                    if row["journal_turn_id"] is not None:
                        self.journal.finish_turn(row["journal_turn_id"], status="crashed", final_text="",
                                                 finished_at=now, transaction_cursor=cursor)
                    cursor.execute("UPDATE qq_official_turn_executions SET checkpoint_json=NULL,state='cancelled',reason_code='turn_failed',updated_at=? WHERE execution_id=? AND plan_id IS NULL",
                                   (now, row["execution_id"]))

            await self._calls(report)
            if self.sender_wake:
                self.sender_wake()
            return {"status": "failed"}

        finally:
            if handle.execution_kind == 'chat':
                await self._calls(self._release, handle)

    async def _lease_abort(self, life, reason='scope_lease_lost'):
        try:
            outcome = await life.close_interrupted(reason, scope_abort=life.handle.execution_kind == 'chat')
        except (ExecutionFenceLost, LeaseLost):
            outcome = 'abandoned'
        if outcome not in {'retried', 'notified'}:
            outcome = 'abandoned'
        observe(self.observer, 'turn_abort', outcome)
        logger.warning('QQ turn lease lost: %s', outcome)
        if outcome == 'notified':
            life.platform.wake()
        return {'status': 'retried' if outcome == 'retried' else 'cancelled'}

    def _renew(self, handle):
        now = int(self.clock())
        with self.outbox.deliveries.transaction() as cursor:
            renew_execution(cursor, token=self.token, handle=handle, now=now)

    def _release(self, handle):
        with self.outbox.deliveries.transaction() as cursor:
            release_execution(cursor, token=self.token, handle=handle)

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
        life.platform = platform
        return life

    async def _execute(self, life, inbound, text, checkpoint, mid_turn):
        platform, handle = life.platform, life.handle
        if await platform.ready(inbound.endpoint) is not None:
            await life.assert_current()
            raise RuntimeError("official_turn_platform_not_ready")
        if handle.execution_kind == "command":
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
        else:
            if workspace_owner(handle.endpoint) in self.operations_owners:
                extra_kwargs = dict(final_stream_sink=ReplyStream(platform), final_stream_state=FinalStreamState())
            else:
                # A streamed fragment cannot be taken back if the model dies before its final checkpoint.
                extra_kwargs = dict(checkpoint_state=checkpoint['loop'], checkpoint_sink=lambda state: life.save_checkpoint(state, checkpoint['source']),
                                    idempotency_key_prefix=f'turn:{handle.execution_id}')
            if mid_turn is not None:
                async def feedback_provider():
                    notes: list[str] = []
                    for info in self.orchestrator.running_tasks.list_for_endpoint(handle.endpoint):
                        notes.extend(self.orchestrator.running_tasks.drain_feedback(info.task_id))
                    end = next((i for i, item in enumerate(mid_turn.pending) if getattr(item, 'resuming_execution_id', None)), len(mid_turn.pending))
                    queued = mid_turn.pending[:end]
                    del mid_turn.pending[:end]
                    if queued:
                        merged_lines = await self._calls(self._drain_mid_turn_lines, handle, queued)
                        if merged_lines:
                            notes.append("[新消息]\n" + "\n".join(merged_lines))
                    return notes
                extra_kwargs["feedback_provider"] = feedback_provider
            seconds = min(self.model_timeout_seconds, max(0, handle.deadline_at - self.clock()))
            async with asyncio.timeout(seconds):
                await self.orchestrator.run(
                    inbound, platform, text, durable_lifecycle=life,
                    **extra_kwargs,
                )
        return {"status": life.delivery_outcome}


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
    media = getattr(runtime, "media_service", None)
    if media is not None:
        service_options["media_factory"] = media.foreground
    files = getattr(runtime, "file_service", None)
    if files is not None:
        service_options["generation_factory"] = files.generation.foreground
    agents = runtime.agent_service
    service = PlatformChatService(app, **service_options)
    orchestrator = build_platform_chat_orchestrator(app, service=service)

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
                allow_group_default=owner is not None,
                allow_effort_group_default=(owner is not None or role in {"owner", "admin"}),
                auto_effort=auto_effort,
                global_model=True,
            )

        async def host_policy(_inbound):
            def read():
                with life.effect_scope(inbound) as cursor:
                    return policy(cursor)
            return await runtime._calls(read)

        tasks = app.running_tasks
        if agents is not None:
            from .background_agents import AgentCommands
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
        file_provider=lambda: runtime.file_service,
    )
