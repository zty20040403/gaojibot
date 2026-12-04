"""Account namespaces used by the shared storage, independent of a listener."""
import unittest

from src.plugins.ai_chat.conversation_keys import account_job_kind
from src.plugins.ai_chat.conversation_scope import ConversationScope
from src.plugins.ai_chat.delivery import DeliveryStore
from src.plugins.ai_chat.ledger import MessageLedger
from src.plugins.ai_chat.message_ir import MessageBody, MentionNode, TextNode
from src.plugins.ai_chat.platform_delivery.lease import advisory_key_for
from src.plugins.ai_chat.platform_delivery.store import AccountEndpointStore, IngressError
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, BackgroundToolSource, EndpointKey
from tests.postgres_fixture import postgres_for_test


class PlatformStorageAccountsTests(unittest.TestCase):
    def setUp(self):
        self.database = postgres_for_test(self)
        self.store = AccountEndpointStore(self.database)
        self.ledger = MessageLedger(self.database)
        self.deliveries = DeliveryStore(self.database, recover_interrupted=False)
        self.addCleanup(self.store.close)
        self.addCleanup(self.ledger.close)
        self.addCleanup(self.deliveries.close)
        self.accounts = [AccountKey('qq-official', 'TEST_QQ_APP', 'test'),
                         AccountKey('discord', 'TEST_DISCORD_APP', 'test'),
                         AccountKey('discord', 'TEST_DISCORD_APP_2', 'test'),
                         AccountKey('discord', 'TEST_DISCORD_APP', 'sandbox')]

    def test_accounts_same_native_id_keep_distinct_storage_and_keys(self):
        endpoints = [EndpointKey(account, 'group', 'TEST_SAME_ID') for account in self.accounts]
        records = []
        for endpoint in endpoints:
            account = endpoint.account
            self.store.ensure_account(account)
            self.store.ensure_account(account)
            with self.store.transaction() as cursor:
                self.store._endpoint(cursor, endpoint, 100)
                row = cursor.execute('SELECT platform FROM qq_official_accounts WHERE account_key=?', (account.key,)).fetchone()
                self.assertEqual(row['platform'], account.platform)
            actor = (ActorKey(account, 'group_member', endpoint.native_conversation_id, 'TEST_USER')
                     if account.platform == 'qq-official' else ActorKey(account, 'user', '', 'TEST_USER'))
            records.append(self.ledger.record_message(endpoint.scope, native_message_id='TEST_SAME_MESSAGE',
                sender_native_user_id=actor.native_user_id, sender_display='TEST_USER', actor=actor,
                source_endpoint=endpoint, body=MessageBody((TextNode(0, 'TEST_BODY'),)), occurred_at=100))
        self.assertEqual(len({endpoint.key for endpoint in endpoints}), 4)
        self.assertEqual(len({endpoint.scope.key for endpoint in endpoints}), 4)
        self.assertEqual(len({record.canonical_message_id for record in records}), 4)
        self.assertEqual(len({advisory_key_for(account) for account in self.accounts}), 4)
        self.assertEqual(len({account_job_kind('turn', account.key) for account in self.accounts}), 4)

    def test_discord_private_actor_is_not_the_channel_and_legacy_lane_rejects(self):
        account = self.accounts[1]
        endpoint = EndpointKey(account, 'private', 'TEST_CHANNEL')
        actor = ActorKey(account, 'user', '', 'TEST_USER')
        self.assertTrue(actor.matches_endpoint(endpoint))
        self.assertEqual(BackgroundToolSource(endpoint, actor, 'subagent', 'TEST_JOB', 1).scope, endpoint.scope)
        with self.assertRaises(ValueError):
            ConversationScope('discord', 'private', 'TEST_CHANNEL')
        with self.assertRaisesRegex(ValueError, 'account-bound outbox'):
            self.deliveries.enqueue(idempotency_key='TEST_KEY', source_scope_key=endpoint.scope.key,
                                    target_scope=endpoint.scope, body=MessageBody(()))

    def test_discord_ledger_retains_actor_and_bot_domains_across_channels(self):
        account = self.accounts[1]
        user = ActorKey(account, 'user', '', 'TEST_USER')
        bot = ActorKey(account, 'bot', '', 'TEST_BOT')
        first = EndpointKey(account, 'private', 'TEST_CHANNEL')
        second = EndpointKey(account, 'group', 'TEST_GROUP')
        messages = []
        for endpoint in (first, second):
            messages.append(self.ledger.record_message(endpoint.scope, native_message_id='TEST_MESSAGE',
                sender_native_user_id=user.native_user_id, sender_display='TEST_USER', actor=user,
                source_endpoint=endpoint, body=MessageBody(()), occurred_at=100))
            self.assertEqual(self.ledger.actor_identity_for_principal(endpoint, messages[-1].sender_principal_id)[0], user)
        self.assertEqual(messages[0].sender_principal_id, messages[1].sender_principal_id)
        sent = self.ledger.record_message(first.scope, native_message_id='TEST_SENT', direction='outbound',
            sender_native_user_id=bot.native_user_id, sender_display='TEST_BOT', actor=bot,
            source_endpoint=first, body=MessageBody((MentionNode(0, 'TEST_USER', 'TEST_USER'),)), occurred_at=100)
        self.assertEqual(sent.body.nodes[0].principal_id, messages[0].sender_principal_id)
        self.assertNotEqual(sent.sender_principal_id, messages[0].sender_principal_id)
        with self.assertRaisesRegex(ValueError, 'require actor'):
            self.ledger.record_message(first.scope, native_message_id='TEST_MISSING_ACTOR',
                sender_native_user_id='TEST_USER', sender_display='TEST_USER', body=MessageBody(()), occurred_at=100)
        with self.assertRaisesRegex(ValueError, 'actual bot author'):
            self.ledger.record_message(first.scope, native_message_id='TEST_FAKE_BOT', direction='outbound',
                sender_native_user_id=user.native_user_id, sender_display='TEST_USER', actor=user,
                source_endpoint=first, body=MessageBody(()), occurred_at=100)

    def test_registration_rejects_inconsistent_persisted_platform(self):
        account = self.accounts[1]
        with self.store.transaction() as cursor:
            cursor.execute("INSERT INTO qq_official_accounts(account_key,platform,created_at,updated_at) VALUES (?,'qq-official',1,1)", (account.key,))
        with self.assertRaisesRegex(IngressError, 'platform identity conflict'):
            self.store.ensure_account(account)
