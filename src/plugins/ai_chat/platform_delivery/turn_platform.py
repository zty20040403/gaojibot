"""Shared turn readiness, execution-bound progress and outbox handoff."""
from __future__ import annotations

from dataclasses import dataclass, field
import time

from ..platform_types import AccountKey, InboundMessage, SendOutcome, SendRequest
from .conversation_control import state
from .identity_store import snapshot
from .lease import LeaseLost, assert_epoch
from .progress import ProgressContext


class PlatformBoundaryError(RuntimeError):
    """Fixed safe diagnostic only; external exceptions are never interpolated."""


@dataclass(frozen=True)
class TransportState:
    account: AccountKey = field(repr=False)
    credentials_ready: bool
    authenticated: bool


@dataclass(frozen=True)
class TurnReadiness:
    blocker: str | None
    delivery_condition: str = "not_checked"


class TurnPlatform:
    stream_enabled = True
    progress_enabled = True

    def __init__(self, inbound: InboundMessage, *, execution,
                 outbox, database_calls, transport_state, sender_wake=None,
                 policy=None, clock=time.time):
        from .executions import ExecutionBinding

        if not isinstance(inbound, InboundMessage) or not isinstance(execution, ExecutionBinding):
            raise PlatformBoundaryError("invalid_turn_binding")
        handle = execution.handle
        if (inbound.endpoint.account.platform != self.platform_name
                or inbound.endpoint != handle.endpoint or inbound.actor != handle.actor
                or inbound.route_epoch != handle.route_epoch or inbound.scope.key != handle.scope_key
                or inbound.native_message_id != handle.source_native_message_id
                or execution.token.account_key != handle.endpoint.account.key
                or handle.result_purpose not in {"final", "background_result"}):
            raise PlatformBoundaryError("turn_binding_mismatch")
        self.account, self.endpoint, self.inbound = inbound.endpoint.account, inbound.endpoint, inbound
        self.execution, self.outbox, self._calls = execution, outbox, database_calls
        # Uploaded media queued by the turn's finish after the reply text.
        self.pending_media = []
        self._transport_state, self._clock = transport_state, clock
        self._sender_wake = sender_wake or (lambda: None)
        self.policy = policy or self.delivery_policy()
        if not isinstance(self.policy, self.delivery_policy):
            raise PlatformBoundaryError("invalid_delivery_policy")
        self.progress = self.progress_emitter(token=execution.token, outbox=outbox,
            current=self._current_progress, database_calls=database_calls, wake=sender_wake)

    def _current_progress(self, cursor, now):
        handle = self.execution.handle
        row = self.execution.current(cursor, now)
        if row["state"] != "executing":
            raise PlatformBoundaryError("progress_execution_unavailable")
        return ProgressContext("execution:" + handle.execution_id, handle.endpoint, handle.actor,
            handle.scope_key, handle.deadline_at, handle.source_native_message_id, handle.canonical_message_id)

    def _endpoint(self, endpoint):
        if endpoint != self.endpoint:
            raise PlatformBoundaryError("endpoint_mismatch")

    def _readiness(self, transport):
        now = int(self._clock())
        with self.outbox.deliveries.transaction() as cursor:
            assert_epoch(cursor, self.execution.token)
            route = cursor.execute("SELECT * FROM qq_official_endpoints WHERE account_key=? AND endpoint_key=? FOR UPDATE",
                                   (self.account.key, self.endpoint.key)).fetchone()
            if route is None:
                return TurnReadiness("endpoint_unavailable")
            handle = self.execution.handle
            if route["generation"] != handle.endpoint_generation or route["route_epoch"] != handle.route_epoch:
                return TurnReadiness("route_changed")
            if route["membership_state"] != "present":
                return TurnReadiness("membership_unavailable")
            blocker = self._native_readiness(cursor, route)
            if blocker is not None:
                return TurnReadiness(blocker)
            if not self.execution.admission(cursor, self.endpoint, self.inbound.actor):
                return TurnReadiness("actor_not_admitted")
            current = self.execution.current(cursor, now)
            if current["state"] not in {"prepared", "executing", "handed_off"}:
                return TurnReadiness("execution_unavailable")
            if now >= handle.deadline_at:
                return TurnReadiness("execution_expired")
            if transport.credentials_ready is not True:
                return TurnReadiness("credentials_unavailable")
            if transport.authenticated is not True:
                return TurnReadiness("transport_not_authenticated")
            if snapshot(cursor, self.account) is None:
                return TurnReadiness("bot_identity_unverified")
            return TurnReadiness(None, self._delivery_condition(route))

    async def readiness(self, endpoint):
        self._endpoint(endpoint)
        try:
            transport = self._transport_state()
        except Exception:
            return TurnReadiness("transport_unavailable")
        if not isinstance(transport, TransportState) or transport.account != self.account:
            return TurnReadiness("transport_account_mismatch")
        try:
            return await self._calls(self._readiness, transport)
        except LeaseLost:
            return TurnReadiness("account_lease_unavailable")
        except Exception:
            return TurnReadiness("execution_or_storage_unavailable")

    async def ready(self, endpoint):
        return (await self.readiness(endpoint)).blocker

    def enqueue_reply(self, cursor, body, *, now, turn_id=None):
        handle = self.execution.handle
        current = self.execution.current(cursor, now)
        if current["state"] == "handed_off":
            if current["plan_id"] is None:
                raise PlatformBoundaryError("silent_execution_has_no_send")
            return str(current["plan_id"])
        if now >= handle.deadline_at:
            raise PlatformBoundaryError("delivery_expired")
        rendered = self._render(cursor, body)
        if rendered.status != "ready":
            raise PlatformBoundaryError("needs_attachment")
        ref = self.outbox.enqueue(
            self.execution.token, rendered=rendered, requester=handle.actor,
            logical_key=self.logical_key(), source_scope_key=handle.scope_key,
            source_canonical_message_id=handle.canonical_message_id,
            turn_id=turn_id if turn_id is not None else current["journal_turn_id"],
            expires_at=handle.deadline_at, purpose=handle.result_purpose,
            source_native_message_id=self.inbound.native_message_id, transaction_cursor=cursor,
        )
        cursor.execute("UPDATE qq_official_turn_executions SET checkpoint_json=NULL,state='handed_off',plan_id=?,handed_off_at=?,updated_at=? WHERE execution_id=?",
                       (ref.plan_id, now, now, handle.execution_id))
        return ref.plan_id

    async def fit_reply(self, text, summarize=None):
        def meta():
            now = int(self._clock())
            with self.outbox.deliveries.transaction() as cursor:
                if self._render(cursor, self._parse_reply(cursor, text)).status == "ready":
                    return None
                row = self.execution.current(cursor, now)
                return row["deadline_at"], row["journal_turn_id"], state(cursor, self.endpoint)["stop_generation"]

        found = await self._calls(meta)
        if found is None:
            return text
        reply, enqueue = await self._long_reply(text, summarize, found)
        if enqueue is not None:
            self.pending_media.append(enqueue)
        return reply

    def _enqueue_fragment(self, text, index):
        now = int(self._clock())
        handle = self.execution.handle
        with self.outbox.deliveries.transaction() as cursor:
            current = self.execution.current(cursor, now)
            rendered = self._render_fragment(cursor, self._parse_reply(cursor, text))
            self.outbox.enqueue(self.execution.token, rendered=rendered, requester=handle.actor,
                logical_key=f"{self.logical_key()}:stream:{index}",
                source_scope_key=handle.scope_key, source_native_message_id=self.inbound.native_message_id,
                source_canonical_message_id=handle.canonical_message_id, turn_id=current["journal_turn_id"],
                expires_at=handle.deadline_at, purpose=handle.result_purpose, transaction_cursor=cursor)

    async def send_fragment(self, text, index):
        await self._calls(self._enqueue_fragment, text, index)
        self._sender_wake()

    def wake(self):
        try:
            self._sender_wake()
        except Exception:
            pass

    async def send(self, request):
        if not isinstance(request, SendRequest):
            return SendOutcome("failed", reason="invalid_send_request")
        self._endpoint(request.endpoint)
        if (request.actor != self.inbound.actor or request.route_epoch != self.execution.handle.route_epoch
                or request.delivery_id != self.logical_key() or request.fragment_id
                or request.reply_to_native_message_id not in {None, self.inbound.native_message_id}):
            return SendOutcome("failed", reason="request_identity_mismatch")
        try:
            def run():
                now = int(self._clock())
                with self.outbox.deliveries.transaction() as cursor:
                    plan_id = self.enqueue_reply(cursor, request.body, now=now)
                    rows = cursor.execute("SELECT delivery_id FROM deliveries WHERE plan_id=? ORDER BY part_index",
                                          (plan_id,)).fetchall()
                    return SendOutcome("pending", receipt={"plan_id": plan_id,
                        "delivery_ids": tuple(row["delivery_id"] for row in rows)}, reason="delivery_pending")
            outcome = await self._calls(run)
        except PlatformBoundaryError as exc:
            reason = str(exc) if str(exc) in {"needs_attachment", "delivery_expired"} else "frozen_delivery_rejected"
            return SendOutcome("failed", reason=reason)
        except LeaseLost:
            return SendOutcome("failed", reason="account_lease_unavailable")
        except Exception:
            return SendOutcome("failed", reason="execution_or_storage_unavailable")
        self.wake()
        return outcome
