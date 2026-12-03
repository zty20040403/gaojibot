"""Ordered sender pump; native preparation, sending and retry policy stay in adapters."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial
import logging
from threading import BoundedSemaphore
import traceback
from weakref import WeakValueDictionary

from ..billing_context import drain
from ..delivery_types import SendOutcome
from .lease import LeaseLost

log = logging.getLogger(__name__)


@dataclass
class SenderSlots:
    limit: int
    send: BoundedSemaphore
    wait: BoundedSemaphore


class SenderUnavailable(RuntimeError):
    """Local wait budget exhausted, not a durable delivery failure."""


def stored_outcome(row, delivery_id):
    if row is None:
        return SendOutcome('failed', 'delivery_not_found', delivery_id)
    return SendOutcome(row['status'], row['wait_reason'] or '', delivery_id)


class SenderPump:
    def __init__(self, account, token, outbox, ledger, *, slots, database_calls, ensure_current,
                 journal=None, poll_seconds=0.5):
        self.account, self.token, self.outbox = account, token, outbox
        self.ledger, self.journal = ledger, journal
        self._slots = slots
        self._calls, self.ensure_current = database_calls, ensure_current
        self.poll_seconds = poll_seconds
        self._tasks = {}
        self._endpoints = WeakValueDictionary()
        self._receipts, self._unrecorded = set(), {}
        self._wake, self._stopped, self._recover_lock = asyncio.Event(), asyncio.Event(), asyncio.Lock()
        self._recovered = self._running = False

    async def _send(self, delivery_id):
        """Adapter's native send policy, including explicitly allowed retries."""
        raise NotImplementedError

    def wake(self):
        self._wake.set()

    async def _fence(self):
        if self._stopped.is_set():
            raise LeaseLost("Official sender stopped")
        try:
            await self.ensure_current()
        except LeaseLost:
            self._halt()
            raise

    async def recover(self):
        async with self._recover_lock:
            if not self._recovered:
                await self._fence()
                self._receipts.update(await self._calls(self.outbox.recover, self.token))
                self._recovered = True
            for delivery_id, (reservation, body) in tuple(self._unrecorded.items()):
                receipt = await self._calls(self.outbox.capture_receipt, reservation, body)
                self._receipts.add(receipt)
                self._unrecorded.pop(delivery_id, None)
            for receipt in tuple(self._receipts):
                await self._calls(self.outbox.finalize, self.token, receipt, ledger=self.ledger, journal=self.journal)
                self._receipts.discard(receipt)

    async def _record(self, reservation, body):
        self._unrecorded[reservation.delivery_id] = (reservation, body)
        receipt = await self._calls(self.outbox.capture_receipt, reservation, body)
        self._receipts.add(receipt)
        self._unrecorded.pop(reservation.delivery_id, None)
        result = await self._calls(self.outbox.finalize, self.token, receipt, ledger=self.ledger, journal=self.journal)
        self._receipts.discard(receipt)
        return result

    def _submit(self, delivery_id):
        if self._stopped.is_set():
            raise LeaseLost("Official sender stopped")
        if delivery_id in self._tasks:
            return self._tasks[delivery_id]
        if not self._slots.send.acquire(blocking=False):
            return None
        task = self._tasks[delivery_id] = asyncio.create_task(self._deliver(delivery_id))
        task.add_done_callback(partial(self._finished, delivery_id))
        return task

    def _finished(self, delivery_id, task):
        del self._tasks[delivery_id]
        self._slots.send.release()
        if not task.cancelled() and (error := task.exception()) and not isinstance(error, LeaseLost):
            log.error('%s send failed delivery=%s: %s %s', self.account.platform, delivery_id, type(error).__name__,
                ' > '.join(f'{f.name}:{f.lineno}' for f in traceback.extract_tb(error.__traceback__)[-4:]))

    async def _deliver(self, delivery_id):
        try:
            if not self._recovered or self._unrecorded or self._receipts:
                await self.recover()
            row = await self._calls(self.outbox.dispatch_row, self.token, delivery_id)
        except Exception:
            self._halt()
            raise
        if row is None or row['status'] != 'pending':
            return stored_outcome(row, delivery_id)
        if not row['dispatchable']:
            return None
        async with self._endpoints.setdefault(row['endpoint_key'], asyncio.Lock()):
            try:
                return await self._send(delivery_id)
            except LeaseLost:
                self._halt()
                raise
            except Exception as error:
                # A platform response awaiting capture is evidence, not an unknown send.
                if delivery_id in self._unrecorded:
                    raise
                try:
                    await drain(asyncio.create_task(self._calls(self.outbox.settle_send_error, self.token, delivery_id)))
                except Exception as settlement:
                    self._halt()
                    log.error('%s send settlement failed delivery=%s: %s', self.account.platform, delivery_id, type(settlement).__name__)
                    raise error from settlement
                raise

    async def send_delivery(self, delivery_id):
        if not self._slots.wait.acquire(blocking=False):
            self.wake()
            raise SenderUnavailable('QQ outbox wait capacity exhausted')
        try:
            while True:
                task = self._submit(delivery_id)
                if task is not None and (result := await asyncio.shield(task)) is not None:
                    return result
                await self._fence()
                try:
                    async with asyncio.timeout(self.poll_seconds):
                        await self._stopped.wait()
                except TimeoutError:
                    pass
        finally:
            self._slots.wait.release()

    async def run(self):
        try:
            while not self._stopped.is_set():
                self._wake.clear()
                await self._fence()
                await self.recover()
                self._running = not self._stopped.is_set()
                due = await self._calls(self.outbox.list_due, self.token, limit=self._slots.limit)
                for delivery_id in due:
                    if self._stopped.is_set() or self._submit(delivery_id) is None:
                        break
                try:
                    async with asyncio.timeout(self.poll_seconds):
                        await self._wake.wait()
                except TimeoutError:
                    pass
        finally:
            await self.stop()

    def _halt(self):
        self._running = False
        self._stopped.set()
        self.wake()
        for task in self._tasks.values():
            if task is not asyncio.current_task() and not task.cancelling():
                task.cancel()

    async def stop(self):
        self._halt()
        await drain(asyncio.gather(*self._tasks.values(), return_exceptions=True))
