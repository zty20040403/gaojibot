"""Exercise the platform storage migration in a disposable local schema."""
import unittest

from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from tests import test_qq_official_outbox_migration as fixture


class PlatformStorageMigrationTests(unittest.TestCase):
    def setUp(self):
        self.schema = fixture.owned_schema()
        self.addCleanup(fixture.drop, self.schema)
        fixture.migrate(self.schema, '0138_turn_tail_cuts')
        self.account = AccountKey('qq-official', 'TEST_QQ_APP', 'test')
        self.endpoint = EndpointKey(self.account, 'group', 'TEST_CHANNEL')
        with fixture.connect(self.schema) as db:
            db.execute("""INSERT INTO qq_official_accounts
                (account_key,enabled,gateway_state,created_at,updated_at)
                VALUES (%s,TRUE,'idle',10,10)""", (self.account.key,))
            db.execute("""INSERT INTO qq_official_endpoints
                (endpoint_key,account_key,kind,native_conversation_id,canonical_scope_key,created_at,updated_at)
                VALUES (%s,%s,%s,%s,%s,10,10)""",
                (self.endpoint.key, self.account.key, self.endpoint.kind,
                 self.endpoint.native_conversation_id, self.endpoint.scope.key))
            fixture.legacy_delivery(db, idempotency_key='TEST_LEGACY')
            actor = ActorKey(self.account, 'group_member', 'TEST_CHANNEL', 'TEST_USER')
            fixture.insert(db, 'delivery_plans', dict(plan_id='TEST_PLAN', idempotency_key='qqp1:'+'a'*64,
                account_key=self.account.key, endpoint_key=self.endpoint.key, requester_actor_key=actor.key,
                source_scope_key=self.endpoint.scope.key, endpoint_generation=1, route_epoch=1, capability_revision=1,
                purpose='final', payload_mode='persistent', manifest_json='{"v":1}', manifest_digest='b'*64,
                digest_scheme='sha256', part_count=1, expires_at=300, priority=0, created_at=10))
            delivery_id = fixture.insert(db, 'deliveries', dict(idempotency_key='TEST_PART',
                source_scope_key=self.endpoint.scope.key, target_platform='qq-official', target_kind='group',
                target_native_conversation_id='TEST_CHANNEL', body_json='{"v":1,"nodes":[]}',
                content_fingerprint='TEST_BODY', status='pending', next_attempt_at=10, created_at=10, updated_at=10,
                plan_id='TEST_PLAN', part_index=0, account_key=self.account.key, endpoint_key=self.endpoint.key,
                requester_actor_key=actor.key, endpoint_generation=1, route_epoch=1, capability_revision=1,
                purpose='final', payload_mode='persistent', variant='primary', payload_digest='c'*64,
                digest_scheme='sha256', priority=0, expires_at=300), 'delivery_id')
            attempt_id = fixture.insert(db, 'delivery_attempts', dict(delivery_id=delivery_id, attempt=1,
                state='dispatched', detail='', started_at=20, account_key=self.account.key,
                endpoint_key=self.endpoint.key, fencing_epoch=1, endpoint_generation=1, route_epoch=1,
                capability_revision=1, send_mode='passive', msg_seq=1, window_charge_state='none',
                payload_mode='persistent', payload_digest='d'*64, digest_scheme='sha256',
                wire_payload_json='{"content":"TEST_BODY"}', send_by_at=200, acceptance='unknown'), 'attempt_id')
            db.execute("UPDATE deliveries SET status='sending',attempts=1,current_attempt_id=%s,claim_epoch=1 WHERE delivery_id=%s",
                       (attempt_id, delivery_id))
            fixture.insert(db, 'delivery_receipts', dict(receipt_id='TEST_RECEIPT', attempt_id=attempt_id,
                account_key=self.account.key, endpoint_key=self.endpoint.key, kind='response',
                native_message_id='TEST_MESSAGE', receipt_digest='e'*64, observed_at=21))
            self.before_accounts = db.execute('SELECT row_to_json(a) FROM qq_official_accounts a').fetchall()
            self.before_endpoints = db.execute('SELECT row_to_json(e) FROM qq_official_endpoints e').fetchall()
            self.before_deliveries = db.execute('SELECT row_to_json(d) FROM deliveries d ORDER BY delivery_id').fetchall()
            self.before_plans = db.execute('SELECT row_to_json(p) FROM delivery_plans p').fetchall()
            self.before_attempts = db.execute('SELECT row_to_json(a) FROM delivery_attempts a').fetchall()
            self.before_receipts = db.execute('SELECT row_to_json(r) FROM delivery_receipts r').fetchall()
            self.before_fks = self.foreign_keys(db)
        fixture.migrate(self.schema, 'head')

    @staticmethod
    def foreign_keys(db):
        return db.execute("""SELECT c.relname,k.conname,pg_get_constraintdef(k.oid)
            FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
            WHERE k.contype='f' AND c.relnamespace=current_schema()::regnamespace
            ORDER BY c.relname,k.conname""").fetchall()

    def test_upgrade_preserves_rows_and_foreign_keys(self):
        with fixture.connect(self.schema) as db:
            account, = db.execute('SELECT row_to_json(a) FROM qq_official_accounts a').fetchone()
            self.assertEqual(account.pop('platform'), 'qq-official')
            self.assertIsNone(account.pop('gateway_resume_url'))
            self.assertEqual([(account,)], self.before_accounts)
            self.assertEqual(db.execute('SELECT row_to_json(e) FROM qq_official_endpoints e').fetchall(), self.before_endpoints)
            self.assertEqual(db.execute('SELECT row_to_json(d) FROM deliveries d ORDER BY delivery_id').fetchall(), self.before_deliveries)
            self.assertEqual(db.execute('SELECT row_to_json(p) FROM delivery_plans p').fetchall(), self.before_plans)
            self.assertEqual(db.execute('SELECT row_to_json(a) FROM delivery_attempts a').fetchall(), self.before_attempts)
            self.assertEqual(db.execute('SELECT row_to_json(r) FROM delivery_receipts r').fetchall(), self.before_receipts)
            self.assertEqual(self.foreign_keys(db), self.before_fks)
            self.assertEqual(db.execute("SELECT is_nullable FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='qq_official_accounts' AND column_name='platform'").fetchone(), ('NO',))

    def test_discord_ordinary_inbox_and_downgrade_refusal(self):
        account = AccountKey('discord', 'TEST_DISCORD_APP', 'test')
        endpoint = EndpointKey(account, 'private', 'TEST_CHANNEL')
        with fixture.connect(self.schema) as db:
            db.execute("""INSERT INTO qq_official_accounts
                (account_key,platform,created_at,updated_at) VALUES (%s,%s,10,10)""",
                (account.key, account.platform))
            db.execute("""INSERT INTO qq_official_endpoints
                (endpoint_key,account_key,kind,native_conversation_id,canonical_scope_key,created_at,updated_at)
                VALUES (%s,%s,%s,%s,%s,10,10)""",
                (endpoint.key, account.key, endpoint.kind, endpoint.native_conversation_id, endpoint.scope.key))
            db.execute("""INSERT INTO qq_official_inbound_events
                (inbox_id,account_key,endpoint_key,endpoint_generation,route_epoch,event_type,
                 native_message_id,received_at,created_at,updated_at)
                VALUES ('TEST_INBOX',%s,%s,1,1,'MESSAGE_CREATE','TEST_MESSAGE',10,10,10)""",
                (account.key, endpoint.key))
        with self.assertRaisesRegex(RuntimeError, 'non_qq_accounts'):
            fixture.migrate(self.schema, '0138_turn_tail_cuts', downgrade=True)
        with fixture.connect(self.schema) as db:
            self.assertEqual(db.execute('SELECT version_num FROM alembic_version').fetchone(), ('0139_platform_storage',))
            self.assertEqual(db.execute("SELECT count(*) FROM qq_official_inbound_events WHERE inbox_id='TEST_INBOX'").fetchone(), (1,))

    def test_orphaned_discord_scope_refuses_downgrade(self):
        account = AccountKey('discord', 'TEST_DISCORD_APP', 'test')
        endpoint = EndpointKey(account, 'private', 'TEST_CHANNEL')
        with fixture.connect(self.schema) as db:
            db.execute('INSERT INTO conversation_settings(scope_key) VALUES (%s)', (endpoint.scope.key,))
        with self.assertRaisesRegex(RuntimeError, 'non_qq_rows'):
            fixture.migrate(self.schema, '0138_turn_tail_cuts', downgrade=True)
        with fixture.connect(self.schema) as db:
            self.assertEqual(db.execute('SELECT scope_key FROM conversation_settings').fetchone(), (endpoint.scope.key,))
            self.assertEqual(db.execute('SELECT version_num FROM alembic_version').fetchone(), ('0139_platform_storage',))

    def test_non_qq_target_is_not_paired_to_account_but_refuses_downgrade(self):
        with fixture.connect(self.schema) as db:
            db.execute("UPDATE deliveries SET target_platform='discord' WHERE idempotency_key='TEST_PART'")
        with self.assertRaisesRegex(RuntimeError, 'non_qq_rows'):
            fixture.migrate(self.schema, '0138_turn_tail_cuts', downgrade=True)
        with fixture.connect(self.schema) as db:
            self.assertEqual(db.execute("SELECT target_platform FROM deliveries WHERE idempotency_key='TEST_PART'").fetchone(), ('discord',))

    def test_empty_downgrade_restores_old_schema(self):
        legacy = EndpointKey(AccountKey('onebot-v11', 'TEST_LEGACY', 'test'), 'group', 'TEST_CHANNEL')
        with fixture.connect(self.schema) as db:
            db.execute('INSERT INTO conversation_settings(scope_key) VALUES (%s)', (legacy.scope.key,))
        fixture.migrate(self.schema, '0138_turn_tail_cuts', downgrade=True)
        with fixture.connect(self.schema) as db:
            self.assertEqual(db.execute('SELECT row_to_json(a) FROM qq_official_accounts a').fetchall(), self.before_accounts)
            self.assertEqual(self.foreign_keys(db), self.before_fks)
