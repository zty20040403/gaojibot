"""Real storage fences, native attempts and receipts for two platforms."""
from dataclasses import replace
import unittest

import psycopg

from src.bot_storage import DatabaseError
from src.plugins.ai_chat.delivery import DeliveryStore
from src.plugins.ai_chat.delivery_types import SendReservation, digest
from src.plugins.ai_chat.message_ir import MessageBody, TextNode
from src.plugins.ai_chat.platform_delivery.inbox import InboxStore
from src.plugins.ai_chat.platform_delivery.lease import DedicatedAccountLease, assert_epoch
from src.plugins.ai_chat.platform_delivery.outbox import OutboxStore, enqueue_plan
from src.plugins.ai_chat.platform_delivery.store import AccountEndpointStore
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey
from tests.postgres_fixture import postgres_for_test


class PlatformStorageIsolationTests(unittest.TestCase):
    def setUp(self):
        self.database = postgres_for_test(self)
        self.store = AccountEndpointStore(self.database, clock=lambda: 100)
        self.deliveries = DeliveryStore(self.database, recover_interrupted=False)
        self.outbox = OutboxStore(self.deliveries, admission=lambda *args: True, clock=lambda: 110)
        self.addCleanup(self.store.close)
        self.addCleanup(self.deliveries.close)
        self.accounts = [AccountKey('qq-official', 'TEST_QQ_APP', 'test'),
                         AccountKey('discord', 'TEST_DISCORD_APP', 'test'),
                         AccountKey('discord', 'TEST_DISCORD_APP_2', 'test'),
                         AccountKey('discord', 'TEST_DISCORD_APP', 'sandbox')]
        self.endpoints = [EndpointKey(a, 'group', 'TEST_SAME_CHANNEL') for a in self.accounts]
        self.actors = [ActorKey(e.account, 'group_member', e.native_conversation_id, 'TEST_USER')
                       if e.account.platform == 'qq-official' else ActorKey(e.account, 'user', '', 'TEST_USER')
                       for e in self.endpoints]
        self.leases, self.tokens = [], []
        for account, endpoint in zip(self.accounts, self.endpoints):
            self.store.ensure_account(account)
            with self.store.transaction() as cursor:
                self.store._endpoint(cursor, endpoint, 100)
            lease = DedicatedAccountLease(self.database.dsn, account, schema=self.database.schema, clock=lambda: 100)
            self.addCleanup(lease.close)
            self.leases.append(lease)
            self.tokens.append(lease.acquire())

    def enqueue(self, index, idem=None):
        endpoint, actor, token = self.endpoints[index], self.actors[index], self.tokens[index]
        key = idem or ('qqp1:' if index == 0 else 'dp1:') + digest(endpoint.key + 'TEST_LOGICAL')
        with self.deliveries.transaction() as cursor:
            return enqueue_plan(cursor, token=token, requester=actor, logical_key='TEST_LOGICAL',
                source_scope_key=endpoint.scope.key, expires_at=300, now=100,
                parts=lambda: (endpoint, [MessageBody((TextNode(0, 'TEST_BODY'),))]),
                authorize=lambda *args: None,
                freeze=lambda _: ('{"v":1}', key, ['TEST_PART_' + digest(endpoint.key)], ['TEST_BODY']),
                conversation=lambda *args: 0, admission=lambda *args: True)

    def fields(self, index, **changes):
        endpoint, token = self.endpoints[index], self.tokens[index]
        fields = dict(account_key=token.account_key, endpoint_key=endpoint.key, fencing_epoch=token.epoch,
            endpoint_generation=1, route_epoch=1, capability_revision=1, send_mode='native', window_id=None,
            msg_seq=None, window_charge_state='none', payload_mode='persistent', payload_digest='a'*64,
            digest_scheme='sha256', wire_payload_json='{"content":"TEST_BODY"}', send_by_at=200)
        fields.update(changes)
        return fields

    def test_each_account_competes_only_with_itself_and_checkpoint_is_atomic(self):
        self.assertEqual(len({token.advisory_key for token in self.tokens}), 4)
        for account, token in zip(self.accounts, self.tokens):
            self.assertIsNotNone(token)
            rival = DedicatedAccountLease(self.database.dsn, account, schema=self.database.schema, clock=lambda: 100)
            self.addCleanup(rival.close)
            self.assertIsNone(rival.acquire())
            self.assertFalse(self.store.unpause(account))
            with self.store.transaction() as cursor:
                assert_epoch(cursor, token, for_update=True)
        account, token = self.accounts[1], self.tokens[1]
        with self.store.transaction() as cursor:
            assert_epoch(cursor, token, for_update=True)
            cursor.execute('UPDATE qq_official_accounts SET session_id=?,durable_seq=?,gateway_resume_url=? WHERE account_key=?',
                           ('TEST_SESSION', 42, 'https://TEST_RESUME.invalid', account.key))
        with self.assertRaisesRegex(RuntimeError, 'TEST_ROLLBACK'), self.store.transaction() as cursor:
            assert_epoch(cursor, token, for_update=True)
            cursor.execute('UPDATE qq_official_accounts SET session_id=?,durable_seq=?,gateway_resume_url=? WHERE account_key=?',
                           ('TEST_NEW_SESSION', 43, 'https://TEST_NEW_RESUME.invalid', account.key))
            raise RuntimeError('TEST_ROLLBACK')
        with self.store.transaction() as cursor:
            row = cursor.execute('SELECT session_id,durable_seq,gateway_resume_url FROM qq_official_accounts WHERE account_key=?', (account.key,)).fetchone()
            self.assertEqual((row['session_id'], row['durable_seq'], row['gateway_resume_url']),
                             ('TEST_SESSION', 42, 'https://TEST_RESUME.invalid'))

    def test_inbox_aliases_are_scoped_and_missing_event_id_is_not_an_alias(self):
        aliases = [InboxStore._aliases(e.account, e, None, 'TEST_SAME_MESSAGE') for e in self.endpoints]
        self.assertTrue(all(len(item) == 1 and item[0][1] == 'message' for item in aliases))
        self.assertEqual(len({item[0][0] for item in aliases}), 4)
        with self.store.transaction() as cursor:
            for i, endpoint in enumerate(self.endpoints):
                inbox = 'TEST_INBOX_' + str(i)
                cursor.execute('''INSERT INTO qq_official_inbound_events
                    (inbox_id,account_key,endpoint_key,endpoint_generation,route_epoch,event_type,native_message_id,
                     received_at,created_at,updated_at) VALUES (?,?,?,1,1,'MESSAGE_CREATE',?,100,100,100)''',
                    (inbox, endpoint.account.key, endpoint.key, 'TEST_SAME_MESSAGE'))
                InboxStore._save_aliases(cursor, endpoint.account, aliases[i], inbox, 100)
            self.assertEqual(cursor.execute('SELECT count(*) FROM qq_official_inbound_dedup').fetchone()[0], 4)

    def test_native_attempt_receipt_and_legacy_or_other_account_cannot_take_over(self):
        plan = self.enqueue(1)
        delivery_id = plan.delivery_ids[0]
        endpoint, token = self.endpoints[1], self.tokens[1]
        with self.deliveries.transaction() as cursor:
            self.assertIsNone(self.outbox.begin_attempt(cursor, delivery_id, token=self.tokens[2],
                expected_attempts=0, fields=self.fields(2), now=110))
            row = self.outbox.begin_attempt(cursor, delivery_id, token=token,
                expected_attempts=0, fields=self.fields(1), now=110)
        attempt_id = row['current_attempt_id']
        reservation = SendReservation(delivery_id, attempt_id, 1, token.epoch, endpoint,
                                      '{"content":"TEST_BODY"}', 'a'*64, 200, 'persistent')
        receipt = self.outbox.record_receipt(reservation, 'TEST_NATIVE_MESSAGE')
        self.assertIsNone(self.outbox.get(self.tokens[2], delivery_id))
        self.assertIsNone(self.deliveries.begin_direct_attempt(delivery_id, now=120))
        self.assertFalse(self.deliveries.mark_committed(delivery_id, native_message_id='TEST_FORGED', now=120))
        with self.assertRaises(DatabaseError) as error, self.store.transaction() as cursor:
            cursor.execute('''INSERT INTO delivery_receipts
                (receipt_id,attempt_id,account_key,endpoint_key,kind,native_message_id,receipt_digest,observed_at)
                VALUES ('TEST_FORGED',?,?,?,'response','TEST_FORGED',?,120)''',
                (attempt_id, self.accounts[2].key, self.endpoints[2].key, 'b'*64))
        self.assertIsInstance(error.exception.__cause__, psycopg.errors.ForeignKeyViolation)
        with self.deliveries.transaction() as cursor:
            row = cursor.execute('SELECT * FROM delivery_receipts WHERE receipt_id=?', (receipt,)).fetchone()
            self.assertEqual((row['attempt_id'], row['account_key'], row['endpoint_key']),
                             (attempt_id, endpoint.account.key, endpoint.key))
            self.assertIsNone(row['applied_at'])
            attempt = cursor.execute('SELECT send_mode,window_id,msg_seq,window_charge_state FROM delivery_attempts WHERE attempt_id=?', (attempt_id,)).fetchone()
            self.assertEqual((attempt['send_mode'], attempt['window_id'], attempt['msg_seq'], attempt['window_charge_state']),
                             ('native', None, None, 'none'))

    def test_native_fields_and_original_qq_attempt_constraints(self):
        discord, qq = self.enqueue(1), self.enqueue(0)
        for index, plan, changes in (
            (1, discord, {'window_id': 'TEST_WINDOW'}), (1, discord, {'msg_seq': 1}),
            (1, discord, {'window_charge_state': 'reserved'}),
            (0, qq, {'send_mode': 'passive', 'msg_seq': None}),
            (0, qq, {'send_mode': 'passive', 'msg_seq': 0}),
            (0, qq, {'send_mode': 'passive', 'msg_seq': 65536}),
            (0, qq, {'send_mode': 'passive', 'msg_seq': 1, 'window_charge_state': 'bad'}),
            (0, qq, {'send_mode': 'proactive', 'msg_seq': 1}),
            (0, qq, {'send_mode': 'proactive', 'window_id': 'TEST_WINDOW'}),
        ):
            with self.subTest(index=index, changes=changes), self.assertRaises(DatabaseError) as error, self.deliveries.transaction() as cursor:
                self.outbox.begin_attempt(cursor, plan.delivery_ids[0], token=self.tokens[index],
                    expected_attempts=0, fields=self.fields(index, **changes), now=110)
            self.assertIsInstance(error.exception.__cause__, psycopg.errors.CheckViolation)
        with self.deliveries.transaction() as cursor:
            row = self.outbox.begin_attempt(cursor, qq.delivery_ids[0], token=self.tokens[0], expected_attempts=0,
                fields=self.fields(0, send_mode='passive', msg_seq=1), now=110)
            self.assertIsNotNone(row['current_attempt_id'])

    def test_ownerless_discord_row_is_rejected_and_mode_is_not_platform_paired(self):
        with self.assertRaises(DatabaseError) as error, self.store.transaction() as cursor:
            cursor.execute('''INSERT INTO deliveries
                (idempotency_key,source_scope_key,target_platform,target_kind,target_native_conversation_id,
                 body_json,content_fingerprint,status,next_attempt_at,created_at,updated_at)
                VALUES ('TEST_OWNERLESS','TEST_SCOPE','discord','group','TEST_CHANNEL',
                        '{}','TEST_DIGEST','pending',100,100,100)''')
        self.assertIsInstance(error.exception.__cause__, psycopg.errors.CheckViolation)
        # The reviewed design deliberately leaves mode/platform pairing to adapters.
        qq = self.enqueue(0)
        with self.deliveries.transaction() as cursor:
            row = self.outbox.begin_attempt(cursor, qq.delivery_ids[0], token=self.tokens[0],
                expected_attempts=0, fields=self.fields(0), now=110)
            self.assertIsNotNone(row['current_attempt_id'])

    def test_receipt_endpoint_cannot_be_reassigned_by_other_account(self):
        plan = self.enqueue(1)
        with self.deliveries.transaction() as cursor:
            row = self.outbox.begin_attempt(cursor, plan.delivery_ids[0], token=self.tokens[1],
                expected_attempts=0, fields=self.fields(1), now=110)
        reservation = SendReservation(plan.delivery_ids[0], row['current_attempt_id'], 1, self.tokens[1].epoch,
                                      self.endpoints[1], '{}', 'a'*64, 200, 'persistent')
        with self.assertRaises(DatabaseError):
            self.outbox.record_receipt(replace(reservation, endpoint=self.endpoints[2]), 'TEST_NATIVE_MESSAGE')
        with self.deliveries.transaction() as cursor:
            self.assertEqual(cursor.execute('SELECT count(*) FROM delivery_receipts').fetchone()[0], 0)
