"""Discord receipts cannot be attached to another delivery's current attempt."""
import unittest

import psycopg

from src.bot_storage import DatabaseError
from src.plugins.ai_chat.adapters.discord.outbox import DiscordOutbox
from src.plugins.ai_chat.adapters.discord.renderer import render_plan
from src.plugins.ai_chat.delivery import DeliveryStore
from src.plugins.ai_chat.message_ir import MessageBody, TextNode
from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey
from tests.fake_discord import BOT, message
from tests.test_discord_adapter_inbox import InboxFixture


class DiscordReceiptIsolationTests(InboxFixture, unittest.TestCase):
    def test_same_endpoint_other_part_attempt_cannot_be_substituted(self):
        deliveries = DeliveryStore(self.database, recover_interrupted=False)
        self.addCleanup(deliveries.close)
        outbox = DiscordOutbox(deliveries, admission=self.store.admitted)
        endpoint = EndpointKey(self.account, 'group', 'TEST_GUILD/TEST_CHANNEL')
        actor = ActorKey(self.account, 'user', '', 'TEST_USER')
        self.accept('MESSAGE_CREATE', message(id='TEST_INPUT', mentions=[BOT]))
        rendered = render_plan(MessageBody((TextNode(0, 'TEST_LINE\n' * 600),)), endpoint)
        ref = outbox.enqueue(self.token, rendered=rendered, requester=actor, logical_key='TEST_REPLY',
            source_scope_key=endpoint.scope.key, expires_at=int(self.store.clock()) + 300,
            source_native_message_id='TEST_INPUT')
        self.assertGreaterEqual(len(ref.delivery_ids), 2)
        first, second = [outbox.prepare(self.token, delivery) for delivery in ref.delivery_ids[:2]]
        with self.assertRaises(DatabaseError) as error, deliveries.transaction() as cursor:
            cursor.execute('UPDATE deliveries SET current_attempt_id=? WHERE delivery_id=?',
                           (second.attempt_id, first.delivery_id))
        self.assertIsInstance(error.exception.__cause__, psycopg.errors.ForeignKeyViolation)
        receipt = outbox.record_receipt(first, 'TEST_NATIVE_FIRST')
        result = outbox.finalize(self.token, receipt, ledger=self.ledger)
        self.assertEqual(result.delivery_id, first.delivery_id)
        self.assertEqual(outbox.get(self.token, first.delivery_id)['status'], 'committed')
        self.assertEqual(outbox.get(self.token, second.delivery_id)['status'], 'sending')
        self.assertEqual(len(self.rows("SELECT * FROM messages WHERE direction='outbound'")), 1)
