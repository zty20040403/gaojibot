"""Real shared inbox transactions; no Discord network connections."""
from unittest.mock import patch
import unittest

from src.discord_api.events import parse_dispatch
from src.discord_api.gateway import GatewaySession
from src.plugins.ai_chat.adapters.discord.authority import DiscordIdentity
from src.plugins.ai_chat.adapters.discord.inbox import DiscordInbox
from src.plugins.ai_chat.ledger import MessageLedger
from src.plugins.ai_chat.platform_delivery.lease import DedicatedAccountLease
from src.plugins.ai_chat.platform_types import AccountKey
from src.plugins.ai_chat.storage.jobs import DurableJobStore
from tests.fake_discord import BOT, CHANNEL, GUILD, message
from tests.postgres_fixture import postgres_for_test


class InboxFixture:
    def setUp(self):
        self.database = postgres_for_test(self)
        self.account = AccountKey('discord', 'TEST_APP', 'test')
        self.identity = DiscordIdentity(self.account, ('TEST_OWNER',), BOT['id'])
        self.ledger = MessageLedger(self.database)
        self.jobs = DurableJobStore(self.database)
        self.store = DiscordInbox(self.database, identity=self.identity, ledger=self.ledger, jobs=self.jobs)
        for item in (self.ledger, self.jobs, self.store):
            self.addCleanup(item.close)
        self.store.ensure_account(self.account)
        self.lease = DedicatedAccountLease(self.database.dsn, self.account, schema=self.database.schema)
        self.addCleanup(self.lease.close)
        self.token = self.lease.acquire()
        self.seq = 0
        self.accept('READY', {'user': BOT, 'session_id': 'TEST_SESSION', 'resume_gateway_url': 'wss://example.invalid/TEST_GATEWAY', 'guilds': []})
        self.accept('GUILD_CREATE', {**GUILD, 'channels': [CHANNEL], 'roles': [
            {'id': GUILD['id'], 'name': 'TEST_EVERYONE', 'permissions': '0'}, *GUILD['roles']]})
        self.store.verify_author(self.token)

    def accept(self, kind, data):
        self.seq += 1
        event = parse_dispatch({'op': 0, 's': self.seq, 't': kind, 'd': data})
        self.identity.update(event)
        return self.store.accept(event, token=self.token)

    def rows(self, query, args=()):
        with self.store.transaction() as cursor:
            return [dict(row) for row in cursor.execute(query, args).fetchall()]


class DiscordInboxTests(InboxFixture, unittest.TestCase):
    def test_transaction_stores_checkpoint_ledger_and_one_job_without_event_alias(self):
        accepted = self.accept('MESSAGE_CREATE', message(mentions=[BOT]))
        self.assertTrue(accepted.ingested.reply_requested)
        self.assertEqual(self.store.checkpoint(self.token), GatewaySession('TEST_SESSION', 3, 'wss://example.invalid/TEST_GATEWAY'))
        self.accept('MESSAGE_CREATE', message(mentions=[BOT]))
        self.assertEqual(len(self.rows('SELECT * FROM messages')), 1)
        self.assertEqual(len(self.rows('SELECT * FROM durable_jobs')), 1)
        self.assertEqual([r['key_kind'] for r in self.rows('SELECT * FROM qq_official_inbound_dedup')], ['message'])
        self.assertEqual(self.rows('SELECT native_conversation_id FROM qq_official_endpoints')[0]['native_conversation_id'], 'TEST_GUILD/TEST_CHANNEL')

    def test_recorded_private_peer_is_available_after_restart(self):
        from src.plugins.ai_chat.platform_types import ActorKey, EndpointKey
        self.accept('MESSAGE_CREATE', message(guild_id=None, channel_id='TEST_DM',
            author={'id': 'TEST_OWNER', 'username': 'TEST_OWNER'}))
        endpoint = EndpointKey(self.account, 'private', 'TEST_DM')
        actor = ActorKey(self.account, 'user', '', 'TEST_OWNER')
        self.identity.channels.clear()
        self.identity.dm_peers.clear()
        self.assertEqual(self.store.private_peers(self.token), [(endpoint, actor)])
        self.identity.restore_private(endpoint, actor)
        with self.store.transaction() as cursor:
            self.assertTrue(self.store.admitted(cursor, endpoint, actor))
        self.identity.owner_user_ids = frozenset()
        self.identity.channels.clear()
        self.identity.dm_peers.clear()
        self.identity.restore_private(endpoint, actor)
        self.assertFalse(self.identity.admitted(endpoint, actor))

    def test_failed_job_enqueue_rolls_back_everything_including_resume_point(self):
        before = self.store.checkpoint(self.token)
        with patch.object(self.jobs, 'enqueue', side_effect=RuntimeError('TEST_ROLLBACK')):
            with self.assertRaisesRegex(RuntimeError, 'TEST_ROLLBACK'):
                self.accept('MESSAGE_CREATE', message(mentions=[BOT]))
        self.assertEqual(self.store.checkpoint(self.token), before)
        for table in ('messages', 'qq_official_messages', 'qq_official_inbound_events', 'durable_jobs'):
            self.assertEqual(self.rows('SELECT * FROM ' + table), [])
        self.store.on_session(self.token, GatewaySession('TEST_BAD', 9999, 'wss://example.invalid/TEST_BAD'))
        self.assertEqual(self.store.checkpoint(self.token), before)
        self.store.on_session(self.token, None)
        self.assertIsNone(self.store.checkpoint(self.token))

    def test_bots_threads_and_unmentioned_chat_do_not_trigger(self):
        for author in (BOT, {**BOT, 'id': 'TEST_OTHER_BOT'}):
            self.accept('MESSAGE_CREATE', message(author=author, mentions=[BOT]))
        self.accept('CHANNEL_CREATE', {**CHANNEL, 'id': 'TEST_THREAD', 'type': 11})
        self.accept('MESSAGE_CREATE', message(channel_id='TEST_THREAD', mentions=[BOT]))
        chat = self.accept('MESSAGE_CREATE', message())
        self.assertFalse(chat.ingested.reply_requested)
        self.assertEqual(len(self.rows('SELECT * FROM messages')), 1)
        self.assertEqual(self.rows('SELECT * FROM durable_jobs'), [])

    def test_role_recheck_does_not_trust_permissions_field(self):
        accepted = self.accept('MESSAGE_CREATE', message(member={'roles': [], 'permissions': '8'}))
        def role():
            with self.store.transaction() as cursor:
                decoded = self.identity.decode(parse_dispatch({'op': 0, 't': 'MESSAGE_CREATE', 's': 4,
                    'd': message(member={'roles': []})}), int(self.store.clock()))
                return self.store.source_role(cursor, decoded.endpoint, decoded.actor,
                    accepted.ingested.canonical_message_id, now=int(self.store.clock()))
        self.assertEqual(role(), 'member')
