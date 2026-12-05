"""An interrupted Discord send remains unknown rather than being replayed."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import httpx

from src.plugins.ai_chat.adapters.discord.outbox import DiscordOutbox
from src.plugins.ai_chat.adapters.discord.renderer import render_plan
from src.plugins.ai_chat.adapters.discord.sender import DiscordSender
from src.plugins.ai_chat.delivery import DeliveryStore
from src.plugins.ai_chat.message_ir import MessageBody, TextNode
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey
from tests.fake_discord import BOT, message
from tests.test_discord_adapter_inbox import InboxFixture


class DiscordUnknownTests(InboxFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        deliveries = DeliveryStore(self.database, recover_interrupted=False)
        self.addCleanup(deliveries.close)
        self.outbox = DiscordOutbox(deliveries, admission=self.store.admitted)
        self.endpoint = EndpointKey(self.account, 'group', 'TEST_GUILD/TEST_CHANNEL')
        self.actor = ActorKey(self.account, 'user', '', 'TEST_USER')
        self.accept('MESSAGE_CREATE', message(id='TEST_INPUT', mentions=[BOT]))

    async def calls(self, fn, *args):
        return fn(*args)

    async def current(self):
        with self.store.transaction() as cursor:
            self.store.epoch_guard(cursor, self.token)

    def sender(self, rest):
        sender = DiscordSender(self.account, self.token, self.outbox, self.ledger,
                               rest=rest, database_calls=self.calls, ensure_current=self.current)
        self.addAsyncCleanup(sender.stop)
        return sender

    def enqueue(self):
        return self.outbox.enqueue(self.token,
            rendered=render_plan(MessageBody((TextNode(0, 'TEST_REPLY'),)), self.endpoint),
            requester=self.actor, logical_key='TEST_REPLY', source_scope_key=self.endpoint.scope.key,
            expires_at=int(self.store.clock()) + 300, source_native_message_id='TEST_INPUT').delivery_ids[0]

    async def assert_not_replayed(self, delivery, rest):
        self.assertEqual(self.outbox.get(self.token, delivery)['status'], 'ambiguous')
        restarted = self.sender(rest)
        await restarted.recover()
        self.assertEqual((await restarted.send_delivery(delivery)).status, 'ambiguous')
        self.assertEqual(rest.create_message.await_count, 1)
        self.assertEqual(self.rows('SELECT * FROM delivery_receipts'), [])
        self.assertEqual(len(self.rows('SELECT * FROM delivery_attempts')), 1)

    async def test_read_timeout_is_unknown_after_sender_restart(self):
        rest = SimpleNamespace(create_message=AsyncMock(side_effect=httpx.ReadTimeout('TEST_TIMEOUT')))
        sender, delivery = self.sender(rest), self.enqueue()
        with self.assertRaises(httpx.ReadTimeout):
            await sender.send_delivery(delivery)
        await sender.stop()
        await self.assert_not_replayed(delivery, rest)

    async def test_cancel_in_flight_is_unknown_after_sender_restart(self):
        started = asyncio.Event()
        async def stalled(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()
        rest = SimpleNamespace(create_message=AsyncMock(side_effect=stalled))
        sender, delivery = self.sender(rest), self.enqueue()
        waiting = asyncio.create_task(sender.send_delivery(delivery))
        try:
            await asyncio.wait_for(started.wait(), 5)
            await sender.stop()
            self.assertIsInstance((await asyncio.gather(waiting, return_exceptions=True))[0], asyncio.CancelledError)
            await self.assert_not_replayed(delivery, rest)
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
