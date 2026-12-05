"""Discord native attempts use the shared pump, ledger and restart settlement."""
import unittest

import httpx

from src.discord_api.http import RestClient
from src.plugins.ai_chat.adapters.discord.outbox import DiscordOutbox
from src.plugins.ai_chat.adapters.discord.renderer import render_plan
from src.plugins.ai_chat.adapters.discord.sender import DiscordSender
from src.plugins.ai_chat.delivery import DeliveryStore
from src.plugins.ai_chat.message_ir import MessageBody, TextNode
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey
from tests.fake_discord import BOT, FakeDiscord, message
from tests.test_discord_adapter_inbox import InboxFixture


class DiscordOutboxTests(InboxFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.deliveries = DeliveryStore(self.database, recover_interrupted=False)
        self.addCleanup(self.deliveries.close)
        self.outbox = DiscordOutbox(self.deliveries, admission=self.store.admitted)
        self.endpoint = EndpointKey(self.account, 'group', 'TEST_GUILD/TEST_CHANNEL')
        self.actor = ActorKey(self.account, 'user', '', 'TEST_USER')
        self.accept('MESSAGE_CREATE', message(id='TEST_INPUT', mentions=[BOT]))

    async def calls(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def current(self):
        with self.store.transaction() as cursor:
            self.store.epoch_guard(cursor, self.token)

    def enqueue(self, text, logical='TEST_REPLY'):
        return self.outbox.enqueue(self.token,
            rendered=render_plan(MessageBody((TextNode(0, text),)), self.endpoint), requester=self.actor,
            logical_key=logical, source_scope_key=self.endpoint.scope.key,
            expires_at=int(self.store.clock()) + 300, source_native_message_id='TEST_INPUT')

    def sender(self, rest):
        return DiscordSender(self.account, self.token, self.outbox, self.ledger,
            rest=rest, database_calls=self.calls, ensure_current=self.current)

    async def test_long_text_parts_fences_nonce_and_receipt_ledger(self):
        ref = self.enqueue('```python\n' + 'TEST_CODE = 1\n' * 400 + '```\n@everyone @here <@&TEST_ROLE>')
        self.assertGreater(len(ref.delivery_ids), 1)
        self.assertFalse(self.enqueue('TEST_CONFLICT').created)
        async with FakeDiscord() as fake:
            rest = RestClient(fake.token, base_url=fake.base_url)
            self.addAsyncCleanup(rest.aclose)
            sender = self.sender(rest)
            self.addAsyncCleanup(sender.stop)
            for delivery_id in ref.delivery_ids:
                result = await sender.send_delivery(delivery_id)
                self.assertEqual(result.status, 'committed')
            sent = [r['payload'] for r in fake.requests if r['method'] == 'POST']
            self.assertEqual(len(sent), len(ref.delivery_ids))
            for part in sent:
                self.assertLessEqual(len(part['content']), 2000)
                self.assertTrue(part['enforce_nonce'])
                self.assertEqual(part['allowed_mentions'], {'parse': [], 'replied_user': False})
                self.assertEqual(sum(line.startswith('```') for line in part['content'].splitlines()) % 2, 0)
            attempts = self.rows('SELECT send_mode,msg_seq,window_id,window_charge_state FROM delivery_attempts')
            self.assertTrue(all(r == {'send_mode': 'native', 'msg_seq': None, 'window_id': None, 'window_charge_state': 'none'} for r in attempts))
            keys = self.rows('SELECT idempotency_key FROM delivery_plans')
            self.assertTrue(all(r['idempotency_key'].startswith('dp1:') for r in keys))
            self.assertEqual(len(self.rows('SELECT * FROM delivery_receipts WHERE applied_at IS NOT NULL')), len(sent))
            self.assertEqual(len(self.rows("SELECT * FROM messages WHERE direction='outbound'")), len(sent))

    async def test_unknown_result_and_restart_do_not_replay(self):
        ref = self.enqueue('TEST_REPLY')
        async with FakeDiscord() as fake:
            rest = RestClient(fake.token, base_url=fake.base_url)
            self.addAsyncCleanup(rest.aclose)
            sender = self.sender(rest)
            fake.drop_response = True
            with self.assertRaises(httpx.RemoteProtocolError):
                await sender.send_delivery(ref.delivery_ids[0])
            self.assertEqual(self.outbox.get(self.token, ref.delivery_ids[0])['status'], 'ambiguous')
            await sender.stop()
            restarted = self.sender(rest)
            self.addAsyncCleanup(restarted.stop)
            await restarted.recover()
            self.assertEqual((await restarted.send_delivery(ref.delivery_ids[0])).status, 'ambiguous')
            self.assertEqual(len([r for r in fake.requests if r['method'] == 'POST']), 1)
            self.assertEqual(self.rows('SELECT * FROM delivery_receipts'), [])

    async def test_captured_receipt_finalizes_after_restart_without_send(self):
        ref = self.enqueue('TEST_RECEIPT')
        reservation = self.outbox.prepare(self.token, ref.delivery_ids[0])
        self.outbox.record_receipt(reservation, 'TEST_NATIVE_RESULT')
        receipts = self.outbox.recover(self.token)
        for receipt in receipts:
            self.outbox.finalize(self.token, receipt, ledger=self.ledger)
        self.assertEqual(self.outbox.get(self.token, ref.delivery_ids[0])['status'], 'committed')
        self.assertEqual(len(self.rows("SELECT * FROM messages WHERE direction='outbound'")), 1)
