"""The shared pump runs native callbacks without QQ state or QQ-owned slots."""
import asyncio
from threading import BoundedSemaphore
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from src.plugins.ai_chat.delivery_types import SendOutcome
from src.plugins.ai_chat.platform_delivery.sender import SenderPump, SenderSlots


class NativePump(SenderPump):
    def __init__(self, *args, send, **kwargs):
        super().__init__(*args, **kwargs)
        self.send = send

    async def _send(self, delivery_id):
        return await self.send(self, delivery_id)


class SenderSeamTests(unittest.IsolatedAsyncioTestCase):
    def slots(self):
        return SenderSlots(1, BoundedSemaphore(1), BoundedSemaphore(2))

    def pump(self, *, slots, send, outbox=None, events=None):
        async def calls(call, *args, **kwargs):
            return call(*args, **kwargs)

        async def fence():
            if events is not None:
                events.append('fence')

        if outbox is None:
            outbox = SimpleNamespace(
                recover=lambda token: (),
                dispatch_row=lambda token, delivery_id: {
                    'status': 'pending', 'dispatchable': True, 'endpoint_key': f'TEST_ENDPOINT_{delivery_id}'},
            )
        pump = NativePump(SimpleNamespace(platform='TEST_PLATFORM'), 'TEST_TOKEN', outbox,
            'TEST_LEDGER', slots=slots, database_calls=calls, ensure_current=fence,
            poll_seconds=0.001, send=send)
        self.addAsyncCleanup(pump.stop)
        return pump

    async def test_runner_slots_are_shared_only_by_pumps_given_that_owner(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def held(pump, delivery_id):
            entered.set()
            await release.wait()
            return SendOutcome('committed', '', delivery_id)

        async def immediate(pump, delivery_id):
            return SendOutcome('committed', '', delivery_id)

        slots = self.slots()
        first = self.pump(slots=slots, send=held)
        peer = self.pump(slots=slots, send=immediate)
        independent = self.pump(slots=self.slots(), send=immediate)
        task = first._submit(1)
        try:
            await asyncio.wait_for(entered.wait(), 5)
            self.assertIsNone(peer._submit(2))
            self.assertEqual((await independent.send_delivery(3)).status, 'committed')
        finally:
            release.set()
            await task
        await asyncio.sleep(0)
        self.assertEqual((await peer.send_delivery(2)).status, 'committed')
        self.assertTrue(slots.send.acquire(blocking=False))
        slots.send.release()
        for _ in range(2):
            self.assertTrue(slots.wait.acquire(blocking=False))
        for _ in range(2):
            slots.wait.release()

    async def test_capture_and_finalize_recovery_do_not_call_native_send_again(self):
        for failure in ('capture', 'finalize'):
            with self.subTest(failure=failure):
                events = []
                pending = {'status': 'pending', 'wait_reason': '', 'dispatchable': True, 'endpoint_key': 'TEST_ENDPOINT'}
                fail_once = True

                def capture(reservation, response):
                    nonlocal fail_once
                    events.append('capture')
                    if failure == 'capture' and fail_once:
                        fail_once = False
                        raise RuntimeError('TEST_CAPTURE_FAILURE')
                    return 'TEST_RECEIPT'

                def finalize(token, receipt, **kwargs):
                    nonlocal fail_once
                    events.append('finalize')
                    if failure == 'finalize' and fail_once:
                        fail_once = False
                        raise RuntimeError('TEST_FINALIZE_FAILURE')
                    pending['status'] = 'committed'
                    return SendOutcome('committed', '', 1)

                async def send(pump, delivery_id):
                    events.append('wire')
                    pending['status'] = 'sending'
                    return await pump._record(SimpleNamespace(delivery_id=delivery_id), {'id': 'TEST_NATIVE'})

                outbox = SimpleNamespace(recover=lambda token: (), dispatch_row=lambda *args: pending,
                    capture_receipt=capture, finalize=finalize, settle_send_error=Mock())
                pump = self.pump(slots=self.slots(), send=send, outbox=outbox, events=events)
                with self.assertLogs('src.plugins.ai_chat.platform_delivery.sender', 'ERROR'):
                    with self.assertRaisesRegex(RuntimeError, 'TEST_.*_FAILURE'):
                        await pump.send_delivery(1)
                self.assertEqual(bool(pump._unrecorded), failure == 'capture')
                self.assertEqual(bool(pump._receipts), failure == 'finalize')
                self.assertEqual((await pump.send_delivery(1)).status, 'committed')
                self.assertFalse(pump._unrecorded)
                self.assertFalse(pump._receipts)
                self.assertEqual(events, ['fence', 'wire', 'capture', 'capture', 'finalize']
                    if failure == 'capture' else ['fence', 'wire', 'capture', 'finalize', 'finalize'])
                self.assertEqual(outbox.settle_send_error.call_count, failure == 'finalize')
