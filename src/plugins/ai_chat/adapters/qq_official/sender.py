"""QQ wire sending, credentials and retry policy on the shared sender pump."""
from __future__ import annotations
import asyncio
import logging
from threading import BoundedSemaphore
import time
import traceback

from src.plugins.ai_chat.billing_context import drain
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey
from src.qq_official.errors import QQAPIError
from .binding import BindingEffect
from ...platform_delivery.lease import LeaseLost, assert_epoch
from ...delivery_types import SendOutcome
from ...platform_delivery.sender import SenderPump, SenderSlots, stored_outcome
from .rate_limit import RateLimiter
from .official_metrics import observe

log = logging.getLogger(__name__)
PASSIVE_UNAVAILABLE = 'proactive_disabled_no_reply_window'
MAX_IN_FLIGHT = 32
_SLOTS = SenderSlots(MAX_IN_FLIGHT, BoundedSemaphore(MAX_IN_FLIGHT), BoundedSemaphore(64))


class OfficialSender(SenderPump):
    def __init__(self, account, token, outbox, rest, ledger, *, database_calls, ensure_current,
                 journal=None, rate_gate=None, clock=time.monotonic, wall_clock=time.time,
                 sleep=asyncio.sleep, poll_seconds=0.5, request_timeout=30, observer=None):
        super().__init__(account, token, outbox, ledger, slots=_SLOTS,
            database_calls=database_calls, ensure_current=ensure_current,
            journal=journal, poll_seconds=poll_seconds)
        self.rest = rest
        self.clock, self.wall_clock, self.sleep = clock, wall_clock, sleep
        self.rate_gate = rate_gate or RateLimiter(clock=clock, sleep=sleep)
        self.request_timeout, self.observer = request_timeout, observer
        self._passive = {}

    async def refresh_group_state(self, endpoint):
        if endpoint.kind != 'group':
            return
        try:
            state = await self.rest.group_bot_state(endpoint.native_conversation_id)
            allowed = state.get('allow_proactive_msg')
            if type(allowed) is not bool:
                return
            def save():
                with self.outbox.deliveries.transaction() as cursor:
                    assert_epoch(cursor, self.token)
                    cursor.execute('''UPDATE qq_official_endpoints SET proactive_state=?,
                        proactive_probe_attempt_id=NULL,proactive_probe_at=NULL,updated_at=? WHERE endpoint_key=? AND account_key=?''',
                        ('allowed' if allowed else 'denied', int(self.wall_clock()), endpoint.key, self.account.key))
            await self._calls(save)
            self.wake()
        except LeaseLost:
            self._halt()
            raise
        except Exception as error:
            frames = traceback.extract_tb(error.__traceback__)[-4:]
            logging.getLogger(__name__).warning('QQ bot_state failed: %s %s', type(error).__name__,
                ' > '.join(f'{frame.name}:{frame.lineno}' for frame in frames))

    async def refresh_bound_groups(self):
        def groups():
            with self.outbox.deliveries.transaction() as cursor:
                return cursor.execute('''SELECT endpoint_key FROM qq_official_endpoints
                    WHERE account_key=? AND kind='group' AND binding_state='active'
                    AND membership_state='present' ''', (self.account.key,)).fetchall()
        for row in await self._calls(groups):
            await self.refresh_group_state(EndpointKey.parse(row['endpoint_key']))

    async def _credential(self, endpoint, route, *, proactive_only=False):
        if route['proactive_state'] != 'denied':
            return 'proactive', None, None
        if proactive_only:
            return None
        source = await self._calls(self.outbox.latest_inbound, endpoint)
        if source is None or self.wall_clock() - source['received_at'] >= 300:
            return None
        msg_id = source['native_message_id']
        current = self._passive.get(endpoint.key)
        if current is None or current['id'] != msg_id:
            history = await self._calls(self.outbox.passive_history, endpoint, msg_id)
            current = self._passive[endpoint.key] = {'id':msg_id, 'used':history['used'], 'seq':history['seq']}
        if current['used'] >= (5 if endpoint.kind == 'group' else 4):
            return None
        current['seq'] += 1
        current['used'] += 1
        return 'passive', msg_id, current['seq']

    async def _send(self, delivery_id):
        auth_retry = plain_retry = conn_retry = False
        while True:
            await self._fence()
            row = await self._calls(self.outbox.get, self.token, delivery_id)
            if row is None or row['status'] != 'pending':
                return stored_outcome(row, delivery_id)
            endpoint = EndpointKey.parse(row['endpoint_key'])
            await self.rate_gate.acquire(endpoint)
            await self._fence()
            route = await self._calls(self.outbox.route, endpoint)
            try:
                prepared = await self.rest.prepare_send(endpoint.kind, endpoint.native_conversation_id)
            except QQAPIError:
                return await self._calls(self.outbox.fail, self.token, delivery_id, 'token_unavailable')
            bot_origin = ActorKey.parse(row['requester_actor_key']).identity_kind == 'bot'
            proactive_only = bot_origin or (row['purpose'] == 'unsolicited' and row['source_canonical_message_id'] is not None)
            credential = await self._credential(endpoint, route, proactive_only=proactive_only)
            if credential is None:
                log.warning('QQ send failed: 这个群没开主动发言，请群主打开')
                return await self._calls(self.outbox.fail, self.token, delivery_id, PASSIVE_UNAVAILABLE)
            mode, msg_id, seq = credential
            reservation = await self._calls(self.outbox.prepare, self.token, delivery_id,
                send_mode=mode, msg_id=msg_id, msg_seq=seq)
            if isinstance(reservation, SendOutcome):
                if mode == 'passive':
                    self._passive[endpoint.key]['used'] -= 1
                return reservation
            denied = await self._calls(self.outbox.attempt_denial, self.token, reservation)
            if denied:
                if mode == 'passive':
                    self._passive[endpoint.key]['used'] -= 1
                return await self._calls(self.outbox.fail, self.token, delivery_id,
                    denied, reservation=reservation)
            started = self.clock()
            payload = reservation.payload()
            error = None
            observe(self.observer, 'send', 'started', mode=mode)
            try:
                async with asyncio.timeout(self.request_timeout):
                    response = await self.rest.send_message(endpoint.kind, endpoint.native_conversation_id, payload, prepared=prepared)
            except QQAPIError as caught:
                error = caught
            except (TimeoutError, asyncio.CancelledError) as caught:
                log.info('QQ send mode=%s seconds=%.2f result=unknown code=timeout', mode, self.clock() - started)
                error = QQAPIError('transport_ambiguous', stage='send')
                await drain(asyncio.create_task(self._calls(self.outbox.fail, self.token, delivery_id,
                    'possibly_not_sent', reservation=reservation, error=error)))
                if isinstance(caught, asyncio.CancelledError):
                    raise
                return SendOutcome('ambiguous', 'possibly_not_sent', delivery_id)
            elapsed = self.clock() - started
            observe(self.observer, 'send', 'unknown' if error and error.accepted is not False else 'confirmed_no' if error else 'accepted',
                mode=mode, seconds=elapsed)
            log.info('QQ send mode=%s seconds=%.2f result=%s code=%s', mode, elapsed,
                error.category if error else 'accepted', error.code if error else 0)
            if error is None:
                return await drain(asyncio.create_task(self._record(reservation, response)))
            if error.accepted is not False:
                return await self._calls(self.outbox.fail, self.token, delivery_id,
                    'possibly_not_sent', reservation=reservation, error=error)
            if mode == 'passive':
                self._passive[endpoint.key]['used'] -= 1
            retry, plain, delay = False, False, 0
            if error.code == 40034006:
                reason = 'content_rejected'
            elif error.code == 40034105 and mode == 'proactive':
                await self._calls(self.outbox.deny_proactive, self.token, endpoint)
                retry, reason = not proactive_only, 'proactive_denied'
            elif error.code == 40034128:
                if mode == 'passive':
                    self._passive[endpoint.key]['used'] = 5 if endpoint.kind == 'group' else 4
                reason = PASSIVE_UNAVAILABLE
            elif error.status == 401 or error.category == 'authentication':
                token_manager = getattr(self.rest, 'token_manager', None)
                if token_manager is not None:
                    token_manager.invalidate()
                retry, reason = not auth_retry, 'authentication'
                auth_retry = True
            elif error.status == 429 or error.category == 'rate_limited':
                retry, delay, reason = True, max(1, error.retry_after or 3), 'rate_limited'
            elif payload.get('msg_type') == 2 and not plain_retry and row['variant'] != 'plain_fallback':
                plain_retry, retry, plain, reason = True, True, True, 'markdown_rejected'
            elif error.category == 'connection_failed' and not conn_retry:
                conn_retry, retry, reason = True, True, 'connection_failed'
            else:
                reason = error.category
            result = await self._calls(self.outbox.fail, self.token, delivery_id, reason,
                reservation=reservation, error=error, retry=retry, plain=plain)
            if not retry:
                return result
            if delay:
                await self.sleep(delay)

    async def emit_binding(self, effect: BindingEffect):
        if not _SLOTS.send.acquire(blocking=False):
            return 'failed'
        try:
            await self._fence()
            await self.rate_gate.acquire(effect.endpoint)
            await self._fence()
            prepared = await self.rest.prepare_send('private', effect.endpoint.native_conversation_id)
            await self._fence()
            try:
                await self.rest.send_message('private', effect.endpoint.native_conversation_id,
                    {'msg_type': 0, 'content': f'群绑定码：{effect.code}。5 分钟内在目标群发送此码，使用后即失效。',
                     'msg_id': effect.source_native_message_id, 'msg_seq': 1}, prepared=prepared)
            except QQAPIError as error:
                return 'failed' if error.accepted is False else 'unknown'
            return 'success'
        finally:
            _SLOTS.send.release()
