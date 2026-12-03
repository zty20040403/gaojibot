"""Fenced execution claims, checkpoints and atomic journal/result handoff.

Platform source evidence, rendering and notices are supplied by the adapter and
run on the caller's cursor, inside the same transaction.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import secrets
import time

from ..execution_control import LeaseLost as ToolLeaseLost
from ..platform_types import ActorKey, EndpointKey
from ..scope_lease import claim_scope, renew_scope
from .conversation_control import permitted
from .lease import assert_epoch
from .turn_platform import PlatformBoundaryError

TURN_LEASE_SECONDS = 12


class LifecycleError(RuntimeError):
    """Fixed, operator-safe diagnostic."""


class ExecutionError(RuntimeError):
    pass


class ExecutionFenceLost(ExecutionError, ToolLeaseLost):
    pass


@dataclass(eq=False)
class ExecutionHandle:
    execution_id: str
    inbox_id: str = field(repr=False)
    endpoint: EndpointKey = field(repr=False)
    actor: ActorKey = field(repr=False)
    canonical_message_id: int
    source_native_message_id: str = field(repr=False)
    scope_key: str = field(repr=False)
    endpoint_generation: int
    route_epoch: int
    account_fencing_epoch: int
    execution_revision: int
    lease_generation: int
    deadline_at: int
    result_purpose: str
    execution_kind: str


def assert_execution_current(cursor, *, token, handle: ExecutionHandle, now: int, admission):
    assert_epoch(cursor, token)
    if handle.endpoint.account.key != token.account_key or not admission(cursor, handle.endpoint, handle.actor):
        raise ExecutionFenceLost("turn_not_admitted")
    row = cursor.execute("SELECT * FROM qq_official_turn_executions WHERE execution_id=?",
                         (handle.execution_id,)).fetchone()
    if (row is None or row["account_fencing_epoch"] != token.epoch or handle.account_fencing_epoch != token.epoch
            or row['execution_revision'] != handle.execution_revision or row["state"] in {"cancelled", "needs_attention"}):
        raise ExecutionFenceLost("turn_closed")
    if handle.execution_kind == 'chat' and row['state'] in {'prepared', 'executing'}:
        owned = cursor.execute('''SELECT 1 FROM scope_leases WHERE scope_key=? AND lease_owner=?
            AND lease_generation=? AND expires_at>? FOR UPDATE''',
            (handle.scope_key, token.holder_id, handle.lease_generation, now)).fetchone()
        if not owned:
            raise ExecutionFenceLost('turn_lease_lost')
    if not permitted(cursor, handle.endpoint, canonical=row["canonical_message_id"],
                     commands=row["execution_kind"] == "command"):
        raise ExecutionFenceLost("conversation_stopped_or_replaced")
    return row


@dataclass(frozen=True)
class ExecutionBinding:
    token: object = field(repr=False)
    handle: ExecutionHandle = field(repr=False)
    admission: object = field(repr=False)

    def current(self, cursor, now):
        return assert_execution_current(
            cursor, token=self.token, handle=self.handle, now=now, admission=self.admission,
        )


@dataclass(frozen=True)
class ExecutionDecision:
    state: str
    reason: str = ""
    handle: ExecutionHandle | None = field(default=None, repr=False)
    journal_turn_id: int | None = None
    plan_id: str | None = None


def _issue(row) -> ExecutionHandle:
    return ExecutionHandle(
        row["execution_id"], row["inbox_id"],
        EndpointKey.parse(row["endpoint_key"]), ActorKey.parse(row["requester_actor_key"]),
        row["canonical_message_id"], row["source_native_message_id"], row["scope_key"],
        row["endpoint_generation"], row["route_epoch"], row["account_fencing_epoch"],
        row["execution_revision"], row['job_lease_generation'], row["deadline_at"], row["result_purpose"], row["execution_kind"],
    )


def claim_execution(cursor, *, token, inbox_id: str, now: int, deadline_at: int,
                    admission, result_purpose: str = "final", execution_kind: str = "chat", resuming_execution_id=None) -> ExecutionDecision:
    assert_epoch(cursor, token)
    inbox = cursor.execute("SELECT * FROM qq_official_inbound_events WHERE inbox_id=? AND account_key=?",
                           (inbox_id, token.account_key)).fetchone()
    if inbox is None or inbox["canonical_message_id"] is None:
        raise ExecutionError("turn_source_unavailable")
    message = cursor.execute("SELECT m.*,c.scope_key FROM messages m JOIN conversations c USING(conversation_id) WHERE canonical_message_id=?",
                             (inbox["canonical_message_id"],)).fetchone()
    endpoint, actor = EndpointKey.parse(inbox["endpoint_key"]), ActorKey.parse(message["sender_actor_key"])
    if not admission(cursor, endpoint, actor):
        if resuming_execution_id is not None:
            return ExecutionDecision('cancelled', 'turn_not_admitted')
        raise ExecutionError("turn_source_unavailable")
    if not permitted(cursor, endpoint, canonical=inbox["canonical_message_id"], commands=execution_kind == "command"):
        return ExecutionDecision("cancelled", "conversation_stopped_or_replaced")
    existing = cursor.execute("SELECT * FROM qq_official_turn_executions WHERE inbox_id=?",
                              (inbox["inbox_id"],)).fetchone()
    if resuming_execution_id is not None:
        local_retry = existing['account_fencing_epoch'] == token.epoch and existing['reason_code'] == 'scope_retry_pending'
        if (existing['execution_id'] != resuming_execution_id or existing['state'] not in {'prepared', 'executing'}
                or (existing['account_fencing_epoch'] >= token.epoch and not local_retry)):
            raise ExecutionFenceLost('turn_not_reclaimable')
    elif existing is not None:
        return ExecutionDecision("already_running" if existing["state"] == "executing" else existing["state"])
    if now >= deadline_at:
        return ExecutionDecision('expired', 'turn_deadline_expired')
    gen = claim_scope(cursor, message['scope_key'], token.holder_id, now=now,
                      until=now+TURN_LEASE_SECONDS) if execution_kind == 'chat' else 1
    if resuming_execution_id is not None:
        row = cursor.execute('''UPDATE qq_official_turn_executions SET account_fencing_epoch=?,worker_owner=?,
            job_lease_generation=?,execution_revision=execution_revision+1,updated_at=?,
            reason_code=CASE WHEN reason_code='scope_retry_pending' THEN 'scope_retried' ELSE reason_code END
            WHERE execution_id=? RETURNING *''',
            (token.epoch, token.holder_id, gen, now, resuming_execution_id)).fetchone()
        return ExecutionDecision(row['state'], row['reason_code'], handle=_issue(row), journal_turn_id=row['journal_turn_id'])
    fields = dict(
        execution_id=secrets.token_hex(16), account_key=token.account_key,
        endpoint_key=endpoint.key, requester_actor_key=actor.key, inbox_id=inbox["inbox_id"], job_id=None,
        canonical_message_id=message["canonical_message_id"], source_native_message_id=inbox["native_message_id"],
        scope_key=message["scope_key"], endpoint_generation=inbox["endpoint_generation"], route_epoch=inbox["route_epoch"],
        account_fencing_epoch=token.epoch, worker_owner=token.holder_id, job_lease_generation=gen, execution_revision=1,
        state="prepared", input_digest=hashlib.sha256(inbox["inbox_id"].encode()).hexdigest(), reason_code="",
        result_purpose=result_purpose, execution_kind=execution_kind, deadline_at=deadline_at,
        created_at=now, updated_at=now,
    )
    row = cursor.execute("INSERT INTO qq_official_turn_executions (" + ",".join(fields) + ") VALUES ("
                         + ",".join("?" for _ in fields) + ") RETURNING *", tuple(fields.values())).fetchone()
    return ExecutionDecision("prepared", handle=_issue(row))


def begin_execution(cursor, *, token, handle: ExecutionHandle, now: int, admission, journal_turn_id: int | None):
    row = assert_execution_current(cursor, token=token, handle=handle, now=now, admission=admission)
    cursor.execute("UPDATE qq_official_turn_executions SET state='executing',journal_turn_id=?,started_at=?,updated_at=? WHERE execution_id=?",
                   (journal_turn_id, now, now, row["execution_id"]))


def renew_execution(cursor, *, token, handle, now):
    assert_epoch(cursor, token)
    renew_scope(cursor, handle.scope_key, token.holder_id, handle.lease_generation,
                now=now, until=now+TURN_LEASE_SECONDS)


def release_execution(cursor, *, token, handle):
    cursor.execute('UPDATE scope_leases SET expires_at=0 WHERE scope_key=? AND lease_owner=? AND lease_generation=?',
                   (handle.scope_key, token.holder_id, handle.lease_generation))


class ExecutionLifecycle:
    def __init__(self, *, token, handle: ExecutionHandle, admission, transactions, journal,
                 database_calls, reply_body, fit_reply, scope_abort_notice, usage=None, clock=time.time, shutting_down=lambda: False):
        self.token, self.handle, self.admission = token, handle, admission
        self.transactions, self.journal = transactions, journal
        self._calls, self.usage, self.clock = database_calls, usage, clock
        self.shutting_down = shutting_down
        self.reply_body, self.fit_reply, self.scope_abort_notice = reply_body, fit_reply, scope_abort_notice
        self.platform = None
        self.journal_turn_id: int | None = None
        self.delivery_outcome: str = "pending"
        self.scope_retry = False
        self.failure_reason = 'consumer_execution_interrupted'
        self.failure_trace = None

    def _current(self, cursor):
        return assert_execution_current(
            cursor, token=self.token, handle=self.handle, now=int(self.clock()), admission=self.admission,
        )

    async def assert_current(self):
        def check():
            with self.transactions.transaction() as cursor:
                row = self._current(cursor)
                if int(self.clock()) >= row["deadline_at"]:
                    raise LifecycleError("turn_deadline_expired")
        await self._calls(check)

    def command_source(self, cursor, inbound):
        if (inbound.endpoint != self.handle.endpoint or inbound.actor != self.handle.actor
                or inbound.route_epoch != self.handle.route_epoch or inbound.scope.key != self.handle.scope_key
                or inbound.native_message_id != self.handle.source_native_message_id):
            raise LifecycleError("execution_input_mismatch")
        row = self._current(cursor)
        route = cursor.execute("SELECT generation,route_epoch FROM qq_official_endpoints WHERE endpoint_key=?",
                               (self.handle.endpoint.key,)).fetchone()
        if (row["state"] != "executing" or int(self.clock()) >= row["deadline_at"] or route is None
                or (route["generation"], route["route_epoch"]) != (self.handle.endpoint_generation, self.handle.route_epoch)):
            raise LifecycleError("execution_effect_not_current")
        return row

    @contextmanager
    def effect_scope(self, inbound, *, lock_account=False):
        with self.transactions.transaction() as cursor:
            if lock_account:
                assert_epoch(cursor, self.token, for_update=True)
            self.command_source(cursor, inbound)
            yield cursor

    async def begin(self, *, inbound, selected_profile, objective, prompt_version):
        def run():
            now = int(self.clock())
            with self.transactions.transaction() as cursor:
                row = self._current(cursor)
                if row['state'] == 'executing':
                    self.journal_turn_id = row['journal_turn_id']
                    return self.journal_turn_id
                if row["state"] != "prepared" or row["execution_kind"] != "chat":
                    raise LifecycleError("execution_not_prepared")
                turn = self.journal.start_turn(
                    inbound.scope, trigger_canonical_message_id=self.handle.canonical_message_id,
                    objective=objective, provider=selected_profile.provider_identity,
                    model=selected_profile.model, profile=selected_profile.name,
                    prompt_version=prompt_version, started_at=now, transaction_cursor=cursor,
                )
                begin_execution(cursor, token=self.token, handle=self.handle, now=now,
                                admission=self.admission, journal_turn_id=turn.turn_id)
                self.journal_turn_id = turn.turn_id
                return turn.turn_id

        return await self._calls(run)

    async def save_checkpoint(self, state, source):
        def save():
            payload = (json.dumps({'source': source, 'loop': state}, ensure_ascii=False, separators=(',', ':'))
                       if state['resumable'] else None)
            with self.transactions.transaction() as cursor:
                row = self._current(cursor)
                cursor.execute('UPDATE qq_official_turn_executions SET checkpoint_json=? WHERE execution_id=?',
                               (payload, self.handle.execution_id))
                cursor.execute('UPDATE agent_turns SET checkpoint_json=? WHERE turn_id=?', (payload, row['journal_turn_id']))
        await self._calls(save)

    async def finish(self, *, turn_id, status, trace, final_text, error_code, scope_key):
        if scope_key != self.handle.scope_key or not isinstance(final_text, str):
            raise LifecycleError("execution_result_mismatch")
        if status == 'crashed' and self.scope_retry:
            self.failure_trace = trace
            self.delivery_outcome = 'scope_retry_failed'
            return
        silent = status in {"silence", "aborted", "cancelled"} or not final_text.strip()
        reply_text = final_text if silent or self.platform is None else await self.fit_reply(final_text, trace)

        def run():
            now = int(self.clock())
            with self.transactions.transaction() as cursor:
                row = self._current(cursor)
                if row["state"] == "handed_off":
                    return False
                turn_id_to_finish = row['journal_turn_id']
                if turn_id_to_finish is not None:
                    journal_row = cursor.execute("SELECT status FROM agent_turns WHERE turn_id=? FOR UPDATE",
                                                 (turn_id_to_finish,)).fetchone()
                    if journal_row is None or journal_row["status"] != "running":
                        raise LifecycleError("execution_journal_not_running")
                    payload = trace.to_payload() if trace is not None else {}
                    if error_code:
                        payload["failure"] = {"code": error_code}
                    if trace is not None and trace.model:
                        cursor.execute("UPDATE agent_turns SET provider=?,model=?,profile=? WHERE turn_id=?",
                                       (trace.provider, trace.model, trace.profile, turn_id))
                    recorded = self.journal.finish_turn(
                        turn_id_to_finish, status=status, final_text=final_text,
                        trace_payload=payload or None, input_tokens=trace.input_tokens if trace else 0,
                        output_tokens=trace.output_tokens if trace else 0,
                        total_tokens=trace.total_tokens if trace else 0,
                        finished_at=now, transaction_cursor=cursor,
                    )
                    if recorded is None:
                        raise LifecycleError("execution_journal_missing")
                if self.usage is not None and trace is not None and (trace.input_tokens > 0 or trace.output_tokens > 0):
                    self.usage.record(
                        scope_key=scope_key, source="turn", provider=trace.provider, model=trace.model,
                        input_tokens=trace.input_tokens, output_tokens=trace.output_tokens,
                        cached_tokens=trace.cached_tokens, turn_id=turn_id,
                        occurred_at=now, transaction_cursor=cursor,
                    )
                pending = list(getattr(self.platform, "pending_media", ()) or ())
                if silent or self.platform is None:
                    cursor.execute("UPDATE qq_official_turn_executions SET checkpoint_json=NULL,state='handed_off',plan_id=NULL,handed_off_at=?,updated_at=? WHERE execution_id=?",
                                   (now, now, self.handle.execution_id))
                    self.delivery_outcome = "silent"
                    # A sticker chosen without any reply text still goes out.
                    for enqueue in pending if status == "silence" else ():
                        enqueue(cursor)
                    return bool(pending) and status == "silence"
                try:
                    self.platform.enqueue_reply(cursor, self.reply_body(cursor, self.handle.endpoint, reply_text),
                                                now=now, turn_id=turn_id)
                except PlatformBoundaryError as exc:
                    if str(exc) in {"needs_attachment", "delivery_expired"}:
                        cursor.execute("UPDATE qq_official_turn_executions SET checkpoint_json=NULL,state='cancelled',reason_code=?,updated_at=? WHERE execution_id=?",
                                       (str(exc), now, self.handle.execution_id))
                        self.delivery_outcome = str(exc)
                        return False
                    raise
                # Same transaction, later delivery ids: the sender's per-conversation
                # queue sends the sticker after the reply text.
                for enqueue in pending:
                    enqueue(cursor)
                self.delivery_outcome = "handed_off"
                return True

        enqueued = await self._calls(run)
        if enqueued and self.platform is not None:
            self.platform.wake()

    async def interrupted(self, *, turn_id, reason, trace=None):
        # Only the consumer knows whether the watchdog cancelled the model or the
        # runtime cancelled the entire turn. Keep the checkpoint until it decides.
        self.failure_reason, self.failure_trace = reason, trace

    def _scope_abort(self, cursor, row, now):
        endpoint = self.handle.endpoint
        route = cursor.execute('SELECT generation,route_epoch FROM qq_official_endpoints WHERE endpoint_key=? FOR UPDATE',
                               (endpoint.key,)).fetchone()
        if ((route['generation'], route['route_epoch']) != (self.handle.endpoint_generation, self.handle.route_epoch)
                or not self.admission(cursor, endpoint, self.handle.actor)
                or not permitted(cursor, endpoint, canonical=self.handle.canonical_message_id)):
            return 'abandoned'
        # Pending and ambiguous parts can still reach the user. Don't replay them either.
        part = cursor.execute('''SELECT 1 FROM deliveries WHERE endpoint_key=? AND source_canonical_message_id=?
            AND status NOT IN ('failed','cancelled') LIMIT 1''', (endpoint.key, self.handle.canonical_message_id)).fetchone()
        if not part and now < row['deadline_at'] and row['reason_code'] not in {'scope_retry_pending', 'scope_retried'}:
            cursor.execute("UPDATE qq_official_turn_executions SET reason_code='scope_retry_pending',updated_at=? WHERE execution_id=?",
                           (now, row['execution_id']))
            return 'retried'
        self.scope_abort_notice(cursor, self.platform.outbox, self.token, row, now)
        return 'notified'

    async def close_interrupted(self, reason=None, *, scope_abort=False):
        reason, trace = reason or self.failure_reason, self.failure_trace

        def run():
            now = int(self.clock())
            with self.transactions.transaction() as cursor:
                assert_epoch(cursor, self.token)
                row = cursor.execute("""SELECT * FROM qq_official_turn_executions WHERE execution_id=?
                    AND account_key=? AND account_fencing_epoch=? FOR UPDATE""",
                    (self.handle.execution_id, self.token.account_key, self.token.epoch)).fetchone()
                if row is None or (row["endpoint_key"], row["requester_actor_key"], row["canonical_message_id"], row["scope_key"]) != (
                        self.handle.endpoint.key, self.handle.actor.key, self.handle.canonical_message_id, self.handle.scope_key):
                    raise LifecycleError("execution_source_mismatch")
                if row['execution_revision'] != self.handle.execution_revision:
                    raise ExecutionFenceLost('turn_lease_lost')
                turn_id = self.journal_turn_id
                if row['journal_turn_id'] != turn_id:
                    raise LifecycleError('execution_journal_mismatch')
                if row["state"] not in {"prepared", "executing"}:
                    return row["state"]
                if (reason == 'turn_cancelled_or_owner_lost' and self.shutting_down() and row['checkpoint_json'] is not None
                        and now < row['deadline_at'] and permitted(cursor, self.handle.endpoint, canonical=self.handle.canonical_message_id)):
                    return row['state']
                outcome = self._scope_abort(cursor, row, now) if scope_abort else 'needs_attention'
                if outcome == 'retried':
                    return outcome
                state = 'cancelled' if scope_abort else 'needs_attention'
                cursor.execute("UPDATE qq_official_turn_executions SET checkpoint_json=NULL,state=?,reason_code=?,updated_at=? WHERE execution_id=?",
                               (state, reason, now, self.handle.execution_id))
                if turn_id is not None:
                    payload = trace.to_payload() if trace else {}
                    payload.update(failure={"code": reason}, usage_incomplete=True)
                    cancelled = scope_abort or reason == "turn_cancelled_or_owner_lost" or not permitted(
                        cursor, self.handle.endpoint, canonical=self.handle.canonical_message_id,
                        commands=row["execution_kind"] == "command",
                    )
                    self.journal.finish_turn(
                        turn_id, status="aborted" if cancelled else "crashed", final_text="",
                        trace_payload=payload, input_tokens=trace.input_tokens if trace else 0,
                        output_tokens=trace.output_tokens if trace else 0,
                        total_tokens=trace.total_tokens if trace else 0,
                        finished_at=now, transaction_cursor=cursor,
                    )
                    if self.usage is not None and trace is not None and (trace.input_tokens or trace.output_tokens):
                        self.usage.record(
                            scope_key=self.handle.scope_key, source="turn", provider=trace.provider,
                            model=trace.model, input_tokens=trace.input_tokens, output_tokens=trace.output_tokens,
                            cached_tokens=trace.cached_tokens, turn_id=turn_id, occurred_at=now,
                            transaction_cursor=cursor,
                        )
                return outcome

        return await self._calls(run)
